'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const { normalizeDoi, digestSlug, libraryIdFor, libraryState, getISOWeek } = require('./library');

test('normalizeDoi lowercases and strips resolver prefixes', () => {
  assert.equal(normalizeDoi('10.1002/OBY.70310'), '10.1002/oby.70310');
  assert.equal(normalizeDoi('https://doi.org/10.1002/oby.70310'), '10.1002/oby.70310');
  assert.equal(normalizeDoi('http://dx.doi.org/10.1002/Oby.70310'), '10.1002/oby.70310');
  assert.equal(normalizeDoi('doi:10.1002/oby.70310'), '10.1002/oby.70310');
  assert.equal(normalizeDoi('  10.1002/oby.70310 '), '10.1002/oby.70310');
});

test('normalizeDoi is null-safe', () => {
  assert.equal(normalizeDoi(null), null);
  assert.equal(normalizeDoi(undefined), null);
  assert.equal(normalizeDoi(''), null);
  assert.equal(normalizeDoi('   '), null);
});

test('digestSlug mirrors the pipeline rule', () => {
  assert.equal(digestSlug({ doi: '10.1016/j.cmet.2026.03.016' }), '10-1016_j-cmet-2026-03-016');
  assert.equal(digestSlug({ doi: '10.1016/j.cmet.2026.03.016', pmid: '39012345' }), '10-1016_j-cmet-2026-03-016');
  assert.equal(digestSlug({ pmid: '39012345' }), 'pmid_39012345');
  assert.equal(digestSlug({}), null);
});

test('libraryIdFor prefers raw PMID, then raw DOI, then slug', () => {
  assert.equal(libraryIdFor({ pmid: '1', doi: '10.1/x', paper_id: 's' }), '1');
  assert.equal(libraryIdFor({ pmid: null, doi: '10.1/X', paper_id: 's' }), '10.1/X');
  assert.equal(libraryIdFor({ paper_id: 's' }), 's');
});

test('libraryState precedence: imported > queued > saved_unqueued', () => {
  assert.equal(libraryState({ synced_to_vault: true, vault_imported: true }), 'imported');
  assert.equal(libraryState({ synced_to_vault: false, vault_imported: true }), 'imported');
  assert.equal(libraryState({ synced_to_vault: true, vault_imported: false }), 'queued');
  assert.equal(libraryState({ synced_to_vault: false, vault_imported: false }), 'saved_unqueued');
  assert.equal(libraryState({}), 'saved_unqueued');
  assert.equal(libraryState(null), null);
});

test('getISOWeek', () => {
  assert.equal(getISOWeek(new Date(2026, 9, 12)), '2026-W42');
  assert.equal(getISOWeek(new Date(2026, 0, 1)), '2026-W01');
});
