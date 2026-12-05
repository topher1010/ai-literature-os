'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { stubSupabase, fakeReq, fakeRes } = require('./_lib/test-helpers');
const remove = require('./remove');

test('401 without cookie', async (t) => {
  const db = stubSupabase(t);
  const res = fakeRes();
  await remove(fakeReq({ body: { paperIds: ['1'] }, admin: false }), res);
  assert.equal(res.statusCode, 401);
  assert.equal(db.calls.length, 0);
});

test('deletes by paper_id in.() and reports the count', async (t) => {
  const db = stubSupabase(t).on('DELETE', '/rest/v1/papers', { status: 200, body: [{ paper_id: '1' }, { paper_id: '10.1/x' }] });
  const res = fakeRes();
  await remove(fakeReq({ body: { paperIds: ['1', '10.1/x'] } }), res);
  assert.equal(res.statusCode, 200);
  assert.deepEqual(res.body, { ok: true, removed: 2 });
  const call = db.sent('DELETE', '/rest/v1/papers')[0];
  assert.equal(call.path, '/rest/v1/papers?paper_id=in.(%221%22%2C%2210.1%2Fx%22)');
  assert.equal(call.headers.Prefer, 'return=representation');
});
