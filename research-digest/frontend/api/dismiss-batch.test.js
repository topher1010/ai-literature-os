'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { stubSupabase, fakeReq, fakeRes } = require('./_lib/test-helpers');
const dismiss = require('./dismiss-batch');

test('401 without cookie', async (t) => {
  const db = stubSupabase(t);
  const res = fakeRes();
  await dismiss(fakeReq({ body: { batch: '2026-10-11' }, admin: false }), res);
  assert.equal(res.statusCode, 401);
  assert.equal(db.calls.length, 0);
});

test('upserts the batch with merge-duplicates', async (t) => {
  const db = stubSupabase(t).on('POST', '/rest/v1/dismissed_batches', { status: 201, body: '' });
  const res = fakeRes();
  await dismiss(fakeReq({ body: { batch: ' 2026-10-11 ' } }), res);
  assert.equal(res.statusCode, 200);
  assert.deepEqual(res.body, { ok: true, batch: '2026-10-11' });
  const call = db.sent('POST', '/rest/v1/dismissed_batches')[0];
  assert.deepEqual(call.body, { batch: '2026-10-11' });
  assert.equal(call.headers.Prefer, 'resolution=merge-duplicates,return=minimal');
});
