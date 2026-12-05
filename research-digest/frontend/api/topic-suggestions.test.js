'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { stubSupabase, fakeReq, fakeRes } = require('./_lib/test-helpers');
const route = require('./topic-suggestions');

const TABLE = '/rest/v1/topic_suggestions';

test('401 for anon with Cache-Control: no-store and no database call', async (t) => {
  const db = stubSupabase(t);
  const res = fakeRes();
  await route(fakeReq({ method: 'GET', admin: false }), res);
  assert.equal(res.statusCode, 401);
  assert.equal(res.headers['cache-control'], 'no-store');
  assert.equal(db.calls.length, 0);
});

test('the JS-visible digest-admin cookie alone is not authorization', async (t) => {
  const db = stubSupabase(t);
  const res = fakeRes();
  await route(fakeReq({ method: 'GET', cookie: 'digest-admin=1' }), res);
  assert.equal(res.statusCode, 401);
  assert.equal(db.calls.length, 0);
});

test('405 for POST', async (t) => {
  stubSupabase(t);
  const res = fakeRes();
  await route(fakeReq({ method: 'POST' }), res);
  assert.equal(res.statusCode, 405);
});

test('returns at most 2 pending rows for the server-side env, adds before fades, with no-store', async (t) => {
  const rows = [
    { id: 'a', kind: 'add', theme_key: 'x', draft: { label: 'X <b>', promptLine: 'p', searches: [] }, draft_hash: 'h', trigger_pmids: ['1'], evidence: { weeklyVolume: 6 }, status: 'pending', created_at: '2026-11-01T00:00:00Z' },
    { id: 'f', kind: 'fade', topic_id: 'wearable-activity', draft: { label: 'L' }, draft_hash: 'g', trigger_pmids: null, evidence: null, status: 'pending', created_at: '2026-11-01T00:00:00Z' },
  ];
  const db = stubSupabase(t).on('GET', TABLE, { status: 200, body: rows });
  process.env.TOPIC_SUGGESTIONS_ENV = 'test';
  t.after(() => { delete process.env.TOPIC_SUGGESTIONS_ENV; });
  const res = fakeRes();
  await route(fakeReq({ method: 'GET' }), res);
  assert.equal(res.statusCode, 200);
  assert.equal(res.headers['cache-control'], 'no-store');
  assert.equal(res.body.env, 'test');
  assert.equal(res.body.rows.length, 2);
  assert.deepEqual(res.body.rows[1].trigger_pmids, []);
  assert.deepEqual(res.body.rows[1].evidence, {});
  const call = db.sent('GET', TABLE)[0];
  assert.match(call.path, /env=eq\.test/);
  assert.match(call.path, /status=eq\.pending/);
  assert.match(call.path, /order=kind\.asc,created_at\.desc/);
  assert.match(call.path, /limit=2/);
  assert.equal(call.headers.apikey, 'service-key', 'service key on the server');
});

test('defaults to env production when TOPIC_SUGGESTIONS_ENV is unset', async (t) => {
  const db = stubSupabase(t).on('GET', TABLE, { status: 200, body: [] });
  delete process.env.TOPIC_SUGGESTIONS_ENV;
  const res = fakeRes();
  await route(fakeReq({ method: 'GET' }), res);
  assert.equal(res.statusCode, 200);
  assert.equal(res.body.env, 'production');
  assert.match(db.sent('GET', TABLE)[0].path, /env=eq\.production/);
});

test('502 with detail when Supabase fails', async (t) => {
  stubSupabase(t).on('GET', TABLE, { status: 404, body: { message: 'Could not find the table' } });
  const res = fakeRes();
  await route(fakeReq({ method: 'GET' }), res);
  assert.equal(res.statusCode, 502);
});
