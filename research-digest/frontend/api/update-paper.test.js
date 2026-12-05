'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { stubSupabase, fakeReq, fakeRes } = require('./_lib/test-helpers');
const updatePaper = require('./update-paper');

test('401 without cookie', async (t) => {
  stubSupabase(t);
  const res = fakeRes();
  await updatePaper(fakeReq({ body: { paperId: '1', action: 'vault' }, admin: false }), res);
  assert.equal(res.statusCode, 401);
});

test('legacy actions are disabled: 410 for admin, no DB calls', async (t) => {
  const db = stubSupabase(t);
  const res = fakeRes();
  await updatePaper(fakeReq({ body: { paperId: '1', action: 'vault' } }), res);
  assert.equal(res.statusCode, 410);
  assert.equal(db.calls.length, 0);
});
