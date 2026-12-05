// Tests for topic-check.js: the pure helpers, the intake capacity fixtures,
// draft-prompt construction, and sample scoring against a stub `claude`. No
// network, no LLM.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');

const tc = require('./topic-check');
const topics = require('./topics');
// Frozen 11-topic example config (tests/fixtures/topics-golden.json). Tests
// read this, never your config/topics.json, so applying a topic does not
// change what they assert.
const GOLDEN_TOPICS = path.join(__dirname, '..', 'tests', 'fixtures', 'topics-golden.json');

const quiet = () => {};

test('balancedParentheses', () => {
  assert.equal(tc.balancedParentheses('(a OR b) AND (c)'), true);
  assert.equal(tc.balancedParentheses('(a OR b'), false);
  assert.equal(tc.balancedParentheses('a) OR (b'), false);
  assert.equal(tc.balancedParentheses('plain[tiab]'), true);
});

test('sampleIds is deterministic for a seed and draws without replacement', () => {
  const pop = Array.from({ length: 200 }, (_, i) => String(1000 + i));
  const a = tc.sampleIds(pop, 45, 7);
  const b = tc.sampleIds(pop, 45, 7);
  const c = tc.sampleIds(pop, 45, 8);
  assert.deepEqual(a, b);
  assert.notDeepEqual(a, c);
  assert.equal(new Set(a).size, 45);
  assert.ok(a.every(x => pop.includes(x)));
  assert.equal(tc.sampleIds(['1', '2'], 45, 1).length, 2);
});

test('weekWindows: 26 contiguous, non-overlapping 7-day windows ending today', () => {
  const now = new Date('2026-10-30T12:00:00Z');
  const w = tc.weekWindows(26, now);
  assert.equal(w.length, 26);
  assert.deepEqual([w[0].from, w[0].to], ['2026-10-24', '2026-10-30']);
  assert.deepEqual([w[1].from, w[1].to], ['2026-10-17', '2026-10-23']);
  assert.equal(w[25].from, '2026-05-02');
});

// Capacity fixtures: baseline 330 candidates per weekly run.
test('capacity: one draft at 60 a week projects about 416 over its first 10-day poll and fails alone', () => {
  const i = tc.projectIntake(330, [{ label: 'd', weeklyRate: 60 }]);
  assert.equal(i.projected, 415.7);
  const w = tc.draftWarnings({ draft: { promptLine: 'x', searches: [{ label: 'd', term: 'a' }] }, weeklyRate: 60, intake: i });
  assert.deepEqual(w.map(x => x.code), ['intake-over-400']);
});

test('capacity: two non-overlapping drafts at 40 a week pass alone (about 387) and fail together (about 444)', () => {
  const alone = tc.projectIntake(330, [{ label: 'a', weeklyRate: 40 }]);
  assert.equal(alone.projected, 387.1);
  assert.deepEqual(tc.draftWarnings({ draft: { promptLine: 'x', searches: [] }, weeklyRate: 40, intake: alone }), []);
  const both = tc.projectIntake(330, [{ label: 'a', weeklyRate: 40 }, { label: 'b', weeklyRate: 40 }]);
  assert.equal(both.projected, 444.3);
  assert.deepEqual(tc.draftWarnings({ draft: { promptLine: 'x', searches: [] }, weeklyRate: 40, intake: both }).map(x => x.code), ['intake-over-400']);
});

test('capacity: overlapping new searches are deduplicated by PMID when populations are available', () => {
  const pmids = Array.from({ length: 260 }, (_, i) => String(i));         // 10/week over 26 weeks
  const same = tc.projectIntake(330, [{ label: 'a', weeklyRate: 10, pmids, weeks: 26 }, { label: 'b', weeklyRate: 10, pmids, weeks: 26 }]);
  assert.equal(same.newWeekly, 10);
  const mixed = tc.projectIntake(330, [{ label: 'a', weeklyRate: 10, pmids, weeks: 26 }, { label: 'c', weeklyRate: 5 }]);
  assert.equal(mixed.newWeekly, 15);
  assert.equal(tc.projectIntake(null, [{ label: 'a', weeklyRate: 10 }]).projected, null);
});

test('draftWarnings: parentheses, volume bounds, missing prompt line, unknown baseline', () => {
  const w = tc.draftWarnings({
    draft: { promptLine: '', searches: [{ label: 's', term: '(a OR b' }] },
    weeklyRate: 150,
    intake: { projected: null },
  }).map(x => x.code);
  assert.deepEqual(w, ['unbalanced-parentheses', 'no-prompt-line', 'volume-high', 'intake-unknown']);
  assert.deepEqual(tc.draftWarnings({ draft: { promptLine: 'p', searches: [] }, weeklyRate: 0.5 }).map(x => x.code), ['volume-low']);
  assert.deepEqual(tc.draftWarnings({ draft: { promptLine: 'p', searches: [{ label: 's', term: 'a[tiab]' }] }, weeklyRate: 27 }), []);
});

test('baselineCandidates: mean of the last 4 weekly runs, skipping backfill runs', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'runs-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const write = (name, sources, pubmedWindow = 'edat last 10 days') => {
    fs.mkdirSync(path.join(dir, name));
    fs.writeFileSync(path.join(dir, name, 'run-report.json'), JSON.stringify({ events: [{ stage: 'poll-journals', result: 'embedded', sources, pubmedWindow }] }));
  };
  // pre-pass-2 report shape: no sources, only collected
  fs.mkdirSync(path.join(dir, '20261004T040001'));
  fs.writeFileSync(path.join(dir, '20261004T040001', 'run-report.json'), JSON.stringify({ events: [{ stage: 'poll-journals', result: 'embedded', collected: 210, ranked: 210 }] }));
  write('20261011T040001', { journals: 120, pubmed: 100, biorxiv: 10 });
  write('20261018T040001', { journals: 110, pubmed: 100, biorxiv: 20 });
  write('20261025T040001', { journals: 130, pubmed: 100, biorxiv: 20 });
  write('20261029T153223-backfill', { journals: 208, pubmed: 281, biorxiv: 0 }, 'edat since 2026-09-01');
  write('20260927T040001', { journals: 999, pubmed: 999, biorxiv: 999 });   // 5th weekly run, outside the window
  fs.mkdirSync(path.join(dir, '20261030T000000-noreport'));
  const b = tc.baselineCandidates(dir, 4);
  assert.equal(b.runs.length, 4);
  assert.equal(b.baseline, 230);
  assert.equal(b.runs.find(r => r.run === '20261004T040001').basis, 'collected');
  assert.ok(!b.runs.some(r => r.run.includes('backfill')));
  assert.equal(tc.baselineCandidates(path.join(dir, 'missing')).baseline, null);
});

test('draftDocument inserts the draft as an active topic with new search orders and validates', () => {
  const doc = topics.loadCanonical(GOLDEN_TOPICS);
  const { doc: next, topic } = tc.draftDocument(doc, {
    id: 'leaf-senescence', label: 'Leaf senescence', promptLine: 'Leaf senescence under stress.',
    searches: [{ label: 'Leaf senescence', term: '"leaf senescence"[tiab]' }], calibration: ['"Leaf yellowing under drought" -> Relevance: 6.0, Surprise: 4.0'],
  });
  assert.equal(next.topics.length, doc.topics.length + 1);
  assert.equal(topic.searches[0].order, 14);
  const prompt = topics.buildScoringPrompt(next);
  assert.ok(prompt.includes('- Leaf senescence under stress.'));
  assert.ok(prompt.includes('Leaf yellowing under drought'));
  assert.ok(prompt.indexOf('Leaf yellowing under drought') < prompt.indexOf('unrelated bacterial enzyme'));
  assert.equal(topics.buildPubmedSearches(next).length, 14);
  // A draft whose search label collides with an existing one is invalid.
  assert.throws(() => tc.draftDocument(doc, { id: 'x', label: 'X', promptLine: 'x', searches: [{ label: 'Drought signalling', term: 'a' }] }), /duplicate search label/);
  // Re-checking a topic that already exists replaces it rather than colliding.
  const again = tc.draftDocument(next, { id: 'leaf-senescence', label: 'Leaf senescence v2', promptLine: 'v2', searches: [] });
  assert.equal(again.doc.topics.length, next.topics.length);
});

test('scoreSample: schema-validated results, errors (not zeros) for bad output, and a call budget', () => {
  const papers = Array.from({ length: 20 }, (_, i) => ({ id: String(100 + i), pmid: String(100 + i), title: `T${i}`, abstract: 'a' }));
  let n = 0;
  const call = (prompt) => {
    n++;
    assert.ok(prompt.includes('Score these'));
    if (n === 1) {
      const ids = [...prompt.matchAll(/ID: (\d+)/g)].map(m => m[1]);
      const arr = ids.map((id, i) => ({ id, relevance: i === 0 ? 7.5 : 2.0, surprise: 3, reason: 'r' }));
      arr[1].relevance = 'high';   // invalid score
      arr.pop();                   // one missing
      return { text: '```json\n' + JSON.stringify(arr) + '\n```', models: ['claude-sonnet-5-5'], costUsd: 0.1 };
    }
    return { text: 'Sorry, I cannot score these.', models: ['claude-sonnet-5-5'], costUsd: 0.05 };
  };
  const budget = { max: 6, used: 0 };
  const r = tc.scoreSample(papers, 'PROMPT', budget, { call });
  assert.equal(r.calls, 2);
  assert.equal(budget.used, 2);
  assert.deepEqual(r.models, ['claude-sonnet-5-5']);
  const first = r.results.slice(0, 15);
  assert.equal(first[0].relevance, 7.5);
  assert.equal(first[1].error, 'invalid score');
  assert.equal(first[14].error, 'missing from response');
  assert.ok(r.results.slice(15).every(x => x.error && x.error.startsWith('batch error')));
  const s = tc.scoreSummary(r.results);
  assert.equal(s.scored, 13);
  assert.equal(s.errors, 7);
  assert.equal(s.atOrAbove45, 1);
  // Budget exhausted: remaining batches are skipped, not scored.
  const tight = { max: 6, used: 6 };
  const r2 = tc.scoreSample(papers, 'PROMPT', tight, { call });
  assert.equal(r2.calls, 0);
  assert.ok(r2.results.every(x => x.skipped === 'llm-budget'));
});

test('formatSummary renders errors and a full result without throwing', () => {
  assert.match(tc.formatSummary({ draft: { label: 'X' }, errors: [{ code: 'invalid-draft', message: 'bad' }] }), /ERROR invalid-draft/);
  const out = {
    draft: { label: 'X', promptLine: 'p', searches: [{ label: 's', term: 't' }] }, errors: [], warnings: [{ code: 'volume-low', message: 'm' }],
    weeks: 2, seed: 1, prompt: { sha256: 'abcdef123456' },
    volume: { window: { from: 'a', to: 'b' }, uniquePmids: 3, weeklyRate: 1.5, recentWeeklyRate: 1, weekly: [{ count: 2 }, { count: 1, truncated: true }] },
    coverage: { known: ['1', '2'], covered: ['1'], uncovered: [], unknown: ['2'] },
    sample: { anchors: ['1', '2'] },
    scoring: { model: { used: ['m'], requested: 'sonnet' }, llmCalls: 1, llmCostUsd: 0.1,
      random: { summary: tc.scoreSummary([{ pmid: '9', title: 't', relevance: 5, reason: 'r' }]) },
      anchors: { summary: tc.scoreSummary([]) } },
    intake: { projected: 350, baseline: 300, firstPollEstimate: 50, reldays: 10, baselineRuns: [{ candidates: 300 }], pending: [] },
    eligibleForAutoSuggest: false,
  };
  const text = tc.formatSummary(out);
  assert.match(text, /1 of 2 covered/);
  assert.match(text, /unknown \(esearch error or truncation\): 2/);
  assert.match(text, /volume-low/);
  assert.match(text, /Eligible for automatic suggestion: no/);
});
