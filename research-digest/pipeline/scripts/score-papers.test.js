// Tests for score-papers.js selection: relevance threshold, relevance-first
// ordering, labels, and the absence of the wildcard path (removed 2026-10-13).
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { selectPapers, applyScores, relevanceLabel, CONFIG } = require('./score-papers');

const quiet = () => {};

function paper(id, relevance, surprise) {
  return { id, title: `T ${id}`, sonnetRelevance: relevance, sonnetSurprise: surprise,
           sonnetCombined: parseFloat((0.7 * relevance + 0.3 * surprise).toFixed(2)) };
}

test('selects by relevance threshold only; no wildcard slots', () => {
  assert.equal(CONFIG.wildcardSlots, undefined);
  const scored = [
    paper('low-high-surprise', 2.9, 9.5), // the old wildcard case
    paper('at-threshold', CONFIG.relevanceThreshold, 1),
    paper('unscored', undefined, undefined),
  ];
  const { selected, wildcardCount } = selectPapers(scored, quiet);
  assert.deepEqual(selected.map(p => p.id), ['at-threshold']);
  assert.equal(wildcardCount, 0);
  assert.equal(selected[0].isWildcard, false);
});

test('orders by relevance, then combined, then id; relevanceScore is the relevance', () => {
  const scored = [
    paper('b', 7.0, 2.0),   // combined 5.6
    paper('a', 7.0, 8.0),   // combined 7.3  -> first among the 7.0s
    paper('c', 9.0, 1.0),   // highest relevance despite low surprise
    paper('d', 7.0, 2.0),   // ties b on both; id breaks the tie
  ];
  const { selected } = selectPapers(scored, quiet);
  assert.deepEqual(selected.map(p => p.id), ['c', 'a', 'b', 'd']);
  assert.equal(selected[0].relevanceScore, 9.0);
});

test('labels follow relevance, not the combined score', () => {
  assert.equal(relevanceLabel(6.0), 'high');
  assert.equal(relevanceLabel(5.9), 'medium');
  assert.equal(relevanceLabel(4.5), 'medium');
  assert.equal(relevanceLabel(4.4), 'low');
  const { selected } = selectPapers([paper('x', 4.5, 9.9)], quiet);
  assert.equal(selected[0].relevance, 'medium');
});

test('applyScores marks unscored papers embedding-only and keeps combined for stats', () => {
  const out = applyScores([{ id: 'p' }, { id: 'q' }], { p: { relevance: 6, surprise: 4, reason: 'r' } });
  assert.equal(out[0].scoringMethod, 'full');
  assert.equal(out[0].sonnetCombined, 5.4);
  assert.equal(out[1].scoringMethod, 'embedding-only');
});
