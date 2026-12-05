// Tests for poll-journals.js: bioRxiv paging, the PubMed URL window, and the
// configuration it loads. Frozen test configs only; no network.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('path');

const FIXTURES = path.join(__dirname, '..', 'tests', 'fixtures');
process.env.DIGEST_JOURNALS_CONFIG = path.join(FIXTURES, 'journals-config-test.json');
process.env.DIGEST_TOPICS_FILE = path.join(FIXTURES, 'topics-golden.json');
delete process.env.DIGEST_RUN_DIR;

const topics = require('./topics');
const { fetchBioRxiv, pubmedSearchUrl, PUBMED_SEARCHES, JOURNAL_SWEEPS } = require('./poll-journals');

const NOW = new Date('2026-11-01T09:00:00Z');
const noSleep = async () => {};
const emptySeen = () => ({ pmids: new Set(), dois: new Set() });
const quiet = fn => async () => {
  const log = console.log, err = console.error;
  console.log = console.error = () => {};
  try { await fn(); } finally { console.log = log; console.error = err; }
};

// Relevant records pass the keyword tier (sarcopenia is a high-tier keyword in
// the test config).
function rec(i, { version = '1', relevant = true } = {}) {
  return {
    doi: `10.1101/2026.10.${String(i).padStart(4, '0')}`,
    version,
    title: relevant ? `Sarcopenia study ${i}` : `Galaxy cluster survey ${i}`,
    abstract: relevant ? 'Resistance training restores satellite cell function in older adults.' : 'Stars form in cold clouds.',
    authors: 'A. One; B. Two',
    date: '2026-10-25',
  };
}

// API stub: 30 records per page from a fixed list; total reported as a string.
function api(list, { failAt = new Set(), failTimes = Infinity } = {}) {
  const calls = [];
  const failures = new Map();
  const fetchPage = async (from, to, cursor) => {
    calls.push(cursor);
    if (failAt.has(cursor)) {
      const n = (failures.get(cursor) || 0) + 1;
      failures.set(cursor, n);
      if (n <= failTimes) throw new Error('socket hang up');
    }
    return { collection: list.slice(cursor, cursor + 30), total: Number(String(list.length)), status: 'ok' };
  };
  return { fetchPage, calls };
}

test('pages by records returned until the reported total, including a short last page', quiet(async () => {
  const list = Array.from({ length: 75 }, (_, i) => rec(i));
  const { fetchPage, calls } = api(list);
  const { papers, stats } = await fetchBioRxiv(emptySeen(), { fetchPage, sleep: noSleep, now: NOW });
  assert.deepEqual(calls, [0, 30, 60]);
  assert.equal(stats.pages, 3);
  assert.equal(stats.records, 75);
  assert.equal(stats.total, 75);
  assert.equal(stats.complete, true);
  assert.equal(papers.length, 75);
  assert.equal(stats.from, '2026-10-22');
  assert.equal(stats.to, '2026-11-01');
}));

test('keyword tier filters low-relevance records and counts survivors', quiet(async () => {
  const list = [rec(1), rec(2, { relevant: false }), rec(3), rec(4, { relevant: false })];
  const { papers, stats } = await fetchBioRxiv(emptySeen(), { ...api(list), sleep: noSleep, now: NOW });
  assert.equal(stats.lowFiltered, 2);
  assert.equal(stats.survivors, 2);
  assert.deepEqual(papers.map(p => p.doi), [rec(1).doi, rec(3).doi]);
  assert.ok(papers.every(p => p.source === 'bioRxiv' && p.isPreprint && p.pmid === null));
}));

test('keeps the latest version of a DOI and skips DOIs already seen', quiet(async () => {
  const list = [rec(1), { ...rec(1, { version: '2' }), title: 'Sarcopenia study 1, revised' }, rec(2)];
  const seen = emptySeen();
  seen.dois.add(rec(2).doi);
  const { papers, stats } = await fetchBioRxiv(seen, { ...api(list), sleep: noSleep, now: NOW });
  assert.equal(stats.unique, 2);
  assert.equal(stats.alreadySeen, 1);
  assert.equal(stats.revisions, 1);
  assert.equal(papers.length, 1);
  assert.equal(papers[0].title, 'Sarcopenia study 1, revised');
  assert.ok(seen.dois.has(rec(1).doi), 'survivor marked seen');
}));

test('a page that keeps failing stops paging but keeps fetched records and reports incomplete', quiet(async () => {
  const list = Array.from({ length: 90 }, (_, i) => rec(i));
  const { fetchPage, calls } = api(list, { failAt: new Set([30]) });
  const { papers, stats } = await fetchBioRxiv(emptySeen(), { fetchPage, sleep: noSleep, now: NOW });
  assert.deepEqual(calls, [0, 30, 30, 30]);
  assert.equal(stats.records, 30);
  assert.equal(stats.complete, false);
  assert.match(stats.error, /cursor 30: socket hang up/);
  assert.equal(papers.length, 30);
}));

test('a transient page failure is retried and the run completes', quiet(async () => {
  const list = Array.from({ length: 45 }, (_, i) => rec(i));
  const { fetchPage, calls } = api(list, { failAt: new Set([30]), failTimes: 1 });
  const { stats } = await fetchBioRxiv(emptySeen(), { fetchPage, sleep: noSleep, now: NOW });
  assert.deepEqual(calls, [0, 30, 30]);
  assert.equal(stats.records, 45);
  assert.equal(stats.complete, true);
  assert.equal(stats.error, null);
}));

test('an empty window is complete with zero records', quiet(async () => {
  const fetchPage = async () => ({ collection: [], total: 0, status: 'no posts found' });
  const { papers, stats } = await fetchBioRxiv(emptySeen(), { fetchPage, sleep: noSleep, now: NOW });
  assert.equal(stats.pages, 1);
  assert.equal(stats.records, 0);
  assert.equal(stats.complete, true);
  assert.equal(papers.length, 0);
}));

test('an empty page before the reported total ends paging as incomplete', quiet(async () => {
  const list = Array.from({ length: 30 }, (_, i) => rec(i));
  const fetchPage = async (f, t, cursor) => ({ collection: cursor ? [] : list, total: 100, status: 'ok' });
  const { stats } = await fetchBioRxiv(emptySeen(), { fetchPage, sleep: noSleep, now: NOW });
  assert.equal(stats.records, 30);
  assert.equal(stats.complete, false);
}));

test('keyword searches come from the topics file, in search order, with balanced parentheses', () => {
  const doc = topics.loadCanonical(process.env.DIGEST_TOPICS_FILE);
  assert.deepEqual(PUBMED_SEARCHES, topics.buildPubmedSearches(doc));
  for (const s of PUBMED_SEARCHES) {
    assert.equal((s.term.match(/\(/g) || []).length, (s.term.match(/\)/g) || []).length, s.label);
  }
});

test('PubMed searches window on Entrez date; --since widens the window and the cap', () => {
  const weekly = pubmedSearchUrl('sarcopenia[tiab]');
  assert.match(weekly, /&datetype=edat/);
  assert.match(weekly, /&reldate=10&/);
  assert.match(weekly, /&retmax=500&/);
  assert.doesNotMatch(weekly, /pdat|mindate/);
  const backfill = pubmedSearchUrl('sarcopenia[tiab]', { since: '2026-09-01' });
  assert.match(backfill, /&mindate=2026\/09\/01&maxdate=3000\/01\/01&datetype=edat/);
  assert.match(backfill, /&retmax=5000&/);
  assert.doesNotMatch(backfill, /reldate/);
});

test('journal sweeps load from the journals config', () => {
  assert.deepEqual(JOURNAL_SWEEPS.map(j => j.label), ['Skeletal Muscle', 'JCSM']);
  assert.equal(JOURNAL_SWEEPS.find(j => j.label === 'JCSM').journal, '"J Cachexia Sarcopenia Muscle"[ta]');
});

test('the example journals config has no pubmed_searches key (searches live in topics.json)', () => {
  const example = require('../config/journals-config.example.json');
  assert.equal(example.pubmed_searches, undefined);
});
