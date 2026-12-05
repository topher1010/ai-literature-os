'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { stubSupabase, fakeReq, fakeRes } = require('./_lib/test-helpers');
const feedback = require('./feedback');

test('feedback is retired: 410 for any caller, no DB calls', async (t) => {
  const db = stubSupabase(t);
  for (const opts of [{ admin: true }, { admin: false }, { method: 'GET', admin: false }]) {
    const res = fakeRes();
    await feedback(fakeReq({ body: { selected: ['x'] }, ...opts }), res);
    assert.equal(res.statusCode, 410);
    assert.equal(res.body.error, 'Gone');
  }
  assert.equal(db.calls.length, 0);
});
