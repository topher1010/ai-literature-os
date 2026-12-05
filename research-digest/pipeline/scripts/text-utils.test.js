'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { decodeEntities, decodeDeep } = require('./text-utils');

test('decodes numeric hex and decimal references', () => {
  assert.equal(decodeEntities('Salm&#xf3;n'), 'Salmón');
  assert.equal(decodeEntities('Garc&#237;a'), 'García');
  assert.equal(decodeEntities('&#x3b2;-catenin'), 'β-catenin');
});

test('decodes common named entities and leaves unknown ones alone', () => {
  assert.equal(decodeEntities('Physiology &amp; Behavior'), 'Physiology & Behavior');
  assert.equal(decodeEntities('a &lt; b &gt; c'), 'a < b > c');
  assert.equal(decodeEntities('&bogus; stays'), '&bogus; stays');
});

test('handles double-encoded text and plain strings', () => {
  assert.equal(decodeEntities('&amp;#xf3;'), 'ó');
  assert.equal(decodeEntities('no entities here'), 'no entities here');
  assert.equal(decodeEntities(''), '');
  assert.equal(decodeEntities(null), null);
});

test('rejects out-of-range code points without throwing', () => {
  assert.equal(decodeEntities('&#x110000;'), '&#x110000;');
  assert.equal(decodeEntities('&#0;'), '&#0;');
});

test('decodeDeep walks arrays (author lists)', () => {
  assert.deepEqual(decodeDeep(['A &amp; B', 'Salm&#xf3;n']), ['A & B', 'Salmón']);
  assert.equal(decodeDeep(5), 5);
});
