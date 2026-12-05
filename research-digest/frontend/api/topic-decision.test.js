'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { stubSupabase, fakeReq, fakeRes } = require('./_lib/test-helpers');
const route = require('./topic-decision');

const TABLE = '/rest/v1/topic_suggestions';
const ID = '11111111-2222-3333-4444-555555555555';
const HASH = 'a'.repeat(64);
const body = (action) => ({ id: ID, action, draft_hash: HASH });

test('401 for anon, 405 for GET, 400 for bad bodies; no database calls', async (t) => {
  const db = stubSupabase(t);
  let res = fakeRes();
  await route(fakeReq({ body: body('add'), admin: false }), res);
  assert.equal(res.statusCode, 401);
  res = fakeRes();
  await route(fakeReq({ method: 'GET' }), res);
  assert.equal(res.statusCode, 405);
  for (const bad of [{}, { id: 'x', action: 'add', draft_hash: HASH }, { id: ID, action: 'delete', draft_hash: HASH }, { id: ID, action: 'add', draft_hash: 'short' }]) {
    res = fakeRes();
    await route(fakeReq({ body: bad }), res);
    assert.equal(res.statusCode, 400, JSON.stringify(bad));
  }
  assert.equal(db.calls.length, 0);
});

test('transition table: statuses, kinds and snooze lengths', () => {
  const now = new Date('2026-11-04T12:00:00Z');
  const tr = route.transition;
  assert.deepEqual(tr('add', now).body, { status: 'accepted', decided_at: '2026-11-04T12:00:00.000Z' });
  assert.equal(tr('add', now).kind, 'add');
  assert.equal(tr('fade', now).kind, 'fade');
  assert.equal(tr('fade', now).body.status, 'accepted');
  assert.equal(tr('not-now', now).body.snooze_until, '2027-02-02T12:00:00.000Z');   // +90 days
  assert.equal(tr('not-now', now).kind, 'add');
  assert.equal(tr('keep', now).body.snooze_until, '2027-05-03T12:00:00.000Z');      // +180 days
  assert.equal(tr('keep', now).kind, 'fade');
  assert.deepEqual(tr('never', now).body, { status: 'never', decided_at: '2026-11-04T12:00:00.000Z' });
  assert.equal(tr('never', now).kind, null);
  assert.equal(tr('expired'), null, 'expiry is the monthly job\'s, not a user action');
});

for (const [action, status, kind] of [['add', 'accepted', 'add'], ['fade', 'accepted', 'fade'], ['not-now', 'snoozed', 'add'], ['keep', 'snoozed', 'fade'], ['never', 'never', null]]) {
  test(`${action}: one conditional PATCH on pending + draft_hash + env${kind ? ' + kind' : ''}, 200 with the row`, async (t) => {
    const updated = { id: ID, status, draft_hash: HASH };
    const db = stubSupabase(t).on('PATCH', TABLE, { status: 200, body: [updated] });
    process.env.TOPIC_SUGGESTIONS_ENV = 'test';
    t.after(() => { delete process.env.TOPIC_SUGGESTIONS_ENV; });
    const res = fakeRes();
    await route(fakeReq({ body: body(action) }), res);
    assert.equal(res.statusCode, 200);
    assert.equal(res.headers['cache-control'], 'no-store');
    assert.deepEqual(res.body.row, updated);
    const call = db.sent('PATCH', TABLE)[0];
    assert.match(call.path, new RegExp(`id=eq\\.${ID}`));
    assert.match(call.path, /env=eq\.test/);
    assert.match(call.path, /status=eq\.pending/);
    assert.match(call.path, new RegExp(`draft_hash=eq\\.${HASH}`));
    if (kind) assert.match(call.path, new RegExp(`kind=eq\\.${kind}`)); else assert.doesNotMatch(call.path, /kind=eq/);
    assert.equal(call.headers.Prefer, 'return=representation');
    assert.doesNotMatch(call.headers.Prefer || '', /merge-duplicates/);
    assert.equal(call.body.status, status);
    assert.ok(call.body.decided_at);
    if (status === 'snoozed') assert.ok(call.body.snooze_until); else assert.equal(call.body.snooze_until, undefined);
    assert.equal(db.calls.length, 1, 'no re-read when one row updated');
  });
}

test('idempotent repeat: zero rows updated but the row already has the requested status -> 200, timestamps untouched', async (t) => {
  const row = { id: ID, status: 'accepted', draft_hash: HASH, decided_at: '2026-11-03T00:00:00Z' };
  const db = stubSupabase(t).on('PATCH', TABLE, { status: 200, body: [] }).on('GET', TABLE, { status: 200, body: [row] });
  const res = fakeRes();
  await route(fakeReq({ body: body('add') }), res);
  assert.equal(res.statusCode, 200);
  assert.equal(res.body.repeated, true);
  assert.equal(res.body.row.decided_at, '2026-11-03T00:00:00Z');
  assert.equal(db.sent('PATCH', TABLE).length, 1);
});

test('conflict: a stale tab cannot move applied back to accepted or never to anything -> 409 with the authoritative row', async (t) => {
  for (const current of ['applied', 'never', 'snoozed', 'expired']) {
    const row = { id: ID, status: current, draft_hash: HASH };
    stubSupabase(t).on('PATCH', TABLE, { status: 200, body: [] }).on('GET', TABLE, { status: 200, body: [row] });
    const res = fakeRes();
    await route(fakeReq({ body: body(current === 'never' ? 'add' : 'never') }), res);
    assert.equal(res.statusCode, 409, current);
    assert.equal(res.body.row.status, current);
  }
});

test('a changed draft (hash mismatch) is a conflict, and an unknown id is 404', async (t) => {
  stubSupabase(t).on('PATCH', TABLE, { status: 200, body: [] }).on('GET', TABLE, { status: 200, body: [{ id: ID, status: 'pending', draft_hash: 'b'.repeat(64) }] });
  let res = fakeRes();
  await route(fakeReq({ body: body('add') }), res);
  assert.equal(res.statusCode, 409);
  stubSupabase(t).on('PATCH', TABLE, { status: 200, body: [] }).on('GET', TABLE, { status: 200, body: [] });
  res = fakeRes();
  await route(fakeReq({ body: body('add') }), res);
  assert.equal(res.statusCode, 404);
});

test('502 when the PATCH fails', async (t) => {
  stubSupabase(t).on('PATCH', TABLE, { status: 500, body: 'boom' });
  const res = fakeRes();
  await route(fakeReq({ body: body('add') }), res);
  assert.equal(res.statusCode, 502);
});
