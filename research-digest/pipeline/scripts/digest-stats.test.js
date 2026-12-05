'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { normalizeDoi, doiSlug, matchSaves, auc, computeStats, saveEventStats, classifyMisses } = require('./digest-stats');

test('normalizeDoi strips prefixes and lowercases; rejects non-DOIs', () => {
  assert.equal(normalizeDoi('https://doi.org/10.1038/S42255-026-01570-4'), '10.1038/s42255-026-01570-4');
  assert.equal(normalizeDoi('doi: 10.1101/2026.01.02.123'), '10.1101/2026.01.02.123');
  assert.equal(normalizeDoi('41768273'), null);
  assert.equal(normalizeDoi(null), null);
});

test('doiSlug matches the digest paper_id built by poll-journals', () => {
  assert.equal(doiSlug('10.1038/s42255-026-01570-4'), '10-1038_s42255-026-01570-4');
});

test('matchSaves uses library id, PMID, raw DOI, then slug fallback', () => {
  const digest = [
    { paper_id: 'pmid_1', pmid: '1' },
    { paper_id: '10-1101_2026-01-01-000001', pmid: null, doi: '10.1101/2026.01.01.000001' },
    { paper_id: '10-1101_2026-01-01-000002', pmid: null },          // snapshot shape: no doi column
    { paper_id: 'lib-id-row', pmid: null },
    { paper_id: 'other', pmid: '9' },
  ];
  const saved = [
    { paper_id: '1', pmid: '1' },
    { paper_id: '10.1101/2026.01.01.000001', pmid: null },
    { paper_id: '10.1101/2026.01.01.000002', pmid: null },
    { paper_id: 'lib-id-row', pmid: null },
    { paper_id: '10.9999/nowhere', pmid: null },
  ];
  const m = matchSaves(digest, saved);
  assert.deepEqual([...m.savedIds].sort(),
    ['10-1101_2026-01-01-000001', '10-1101_2026-01-01-000002', 'lib-id-row', 'pmid_1']);
  assert.deepEqual(m.via, { library_id: 1, pmid: 1, doi: 1, doi_slug: 1 });
  assert.deepEqual(m.unmatched.map(u => u.paper_id), ['10.9999/nowhere']);
});

test('matchSaves reports a save that resolves to two digest rows', () => {
  const digest = [{ paper_id: 'pmid_5', pmid: '5' }, { paper_id: 'x', pmid: null, doi: '10.1/a' }];
  const m = matchSaves(digest, [{ paper_id: '5', pmid: '5', doi: '10.1/A' }]);
  assert.equal(m.multi.length, 1);
  assert.equal(m.savedIds.size, 2);
});

test('auc: perfect, inverted, all ties, and empty classes', () => {
  assert.equal(auc([3, 4], [1, 2]), 1);
  assert.equal(auc([1, 2], [3, 4]), 0);
  assert.equal(auc([2, 2], [2, 2, 2]), 0.5);
  assert.equal(auc([3, 1], [2]), 0.5);
  assert.equal(auc([], [1]), null);
});

test('computeStats bins, thresholds, and sources on a small fixture', () => {
  const mk = (id, rel, source, batch) => ({
    paper_id: id, pmid: id, batch, source, added_date: `${batch}T09:00:00Z`,
    sonnet_relevance: rel, sonnet_surprise: 5, sonnet_combined: rel,
    embedding_core: rel / 10, embedding_methods: 0.5, embedding_adjacent: 0.5, embedding_combined: rel / 10,
  });
  const digest = [mk('1', 3.5, 'A', '2026-10-18'), mk('2', 4.5, 'A', '2026-10-18'),
    mk('3', 7, 'B', '2026-10-25'), mk('4', 2.5, 'B', '2026-10-25'), { paper_id: '5', pmid: '5', batch: '2026-10-25', source: 'B' }];
  const s = computeStats({ digest, saved: [{ paper_id: '3', pmid: '3' }, { paper_id: '2', pmid: '2' }] });
  assert.deepEqual(s.bins.map(b => [b.bin, b.stored, b.saved]),
    [['<3.0', 1, 0], ['3.x', 1, 0], ['4.x', 1, 1], ['5.x', 0, 0], ['6.x', 0, 0], ['7+', 1, 1]]);
  assert.equal(s.missingScores.count, 1);
  const t45 = s.thresholds.find(t => t.threshold === 4.5);
  assert.deepEqual([t45.savesRetained, t45.savesTotal, t45.rows], [2, 2, 2]);
  assert.equal(s.auc.cohort, 4);
  assert.equal(s.auc.relevance, 1);
  assert.deepEqual(s.recentBatches.map(b => b.batch), ['2026-10-25', '2026-10-18']);
  assert.deepEqual(s.sources.map(e => [e.source, e.stored, e.saved]), [['B', 3, 1], ['A', 2, 1]]);
});

test('saveEventStats separates click events from unique and newly saved papers', () => {
  const e = saveEventStats([
    { op_id: 'a', library_id: 'L1', newly_saved: true, expander_open: false, created_at: '2026-10-20' },
    { op_id: 'b', library_id: 'L1', newly_saved: false, expander_open: true, created_at: '2026-10-21' },
  ]);
  assert.deepEqual([e.clickEvents, e.uniquePapers, e.newlySaved, e.withExpanderOpen], [2, 1, 1, 1]);
});

test('classifyMisses sorts vault papers by how far they got in the digest', () => {
  const digest = [
    { paper_id: 'pmid_1', pmid: '1', sonnet_relevance: 6.5, source: 'PubMed: Sarcopenia' },
    { paper_id: 'pmid_2', pmid: '2', sonnet_relevance: 3.5, source: 'Journal: Cell Reports' },
  ];
  const papers = ['1', '2', '3', '4', '5'].map(pmid => ({ pmid, file: `p${pmid}.md`, entrez: '2026-10-01' }));
  const m = classifyMisses({
    papers, digest, savedIds: new Set(['pmid_1']), seenPmids: new Set(['1', '2', '3']),
    searchHits: new Map([['4', ['PubMed: Satellite cells']]]),
  });
  assert.deepEqual(m.shown.map(p => [p.pmid, p.saved]), [['1', true]]);
  assert.deepEqual(m.belowDisplay.map(p => [p.pmid, p.relevance]), [['2', 3.5]]);
  assert.deepEqual(m.belowStore.map(p => p.pmid), ['3']);
  assert.deepEqual(m.neverFetchedMatched.map(p => [p.pmid, p.searches]), [['4', ['PubMed: Satellite cells']]]);
  assert.deepEqual(m.neverFetchedNoSearch.map(p => p.pmid), ['5']);
});
