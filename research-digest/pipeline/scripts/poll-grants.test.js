// Tests for poll-grants.js helpers: NIH application type -> "New" badge.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { applTypeFromProjectNum, supportYearFromProjectNum, isNewAward, shouldIngest } = require('./poll-grants');

test('application type is the leading digit of project_num', () => {
  assert.equal(applTypeFromProjectNum('5R01XX000001-03'), '5');
  assert.equal(applTypeFromProjectNum('1R01XX000001-01A1'), '1');
  assert.equal(applTypeFromProjectNum(' 2P30XX000004-20'), '2');
  assert.equal(applTypeFromProjectNum('R01XX000001'), null);
  assert.equal(applTypeFromProjectNum(''), null);
  assert.equal(applTypeFromProjectNum(undefined), null);
});

test('only type 1 (new) and type 2 (competing renewal) are new awards', () => {
  assert.equal(isNewAward('1R01XX000001-01'), true);
  assert.equal(isNewAward('2R01XX000001-06'), true);
  assert.equal(isNewAward('5R01XX000001-03'), false);   // non-competing continuation
  assert.equal(isNewAward('3R01XX000001-02S1'), false); // supplement
  assert.equal(isNewAward('7R01XX000001-04'), false);   // change of grantee
  assert.equal(isNewAward(null), false);
});

test('support year is parsed from the suffix, ignoring amendment/supplement codes', () => {
  assert.equal(supportYearFromProjectNum('1R01XX000001-01A1'), 1);
  assert.equal(supportYearFromProjectNum('5R01XX000002-18'), 18);
  assert.equal(supportYearFromProjectNum('3R01XX000001-02S1'), 2);
  assert.equal(supportYearFromProjectNum('1ZIAXX000003-13'), 13);
  assert.equal(supportYearFromProjectNum('R01XX000001'), null);
});

test('intramural type-1 projects beyond year 1 are not new; year-1 type 1 and any type 2 are', () => {
  assert.equal(isNewAward('1ZIAXX000003-13'), false); // intramural, year 13
  assert.equal(isNewAward('1ZIAXX000003-01'), true);  // first intramural year
  assert.equal(isNewAward('1R01XX000001-01A1'), true);
  assert.equal(isNewAward('2R01XX000002-15A1'), true); // competing renewal
  assert.equal(isNewAward('5R01XX000002-18'), false);
});

test('ingest policy: only new awards enter the digest', () => {
  assert.equal(shouldIngest({ isNew: true }), true);
  assert.equal(shouldIngest({ isNew: false }), false);
  assert.equal(shouldIngest({}), false);
  assert.equal(shouldIngest(null), false);
});

test('new_awards_only can be turned off: then every grant is ingested', () => {
  assert.equal(shouldIngest({ isNew: false }, false), true);
  assert.equal(shouldIngest(null, false), false);
});
