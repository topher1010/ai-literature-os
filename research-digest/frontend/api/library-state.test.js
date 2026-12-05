'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { stubSupabase, fakeReq, fakeRes } = require('./_lib/test-helpers');
const libraryState = require('./library-state');

const PAPERS = '/rest/v1/papers';

test('401 for anon, with Cache-Control: no-store', async (t) => {
  const db = stubSupabase(t);
  const res = fakeRes();
  await libraryState(fakeReq({ method: 'GET', admin: false }), res);
  assert.equal(res.statusCode, 401);
  assert.equal(res.headers['cache-control'], 'no-store');
  assert.equal(db.calls.length, 0);
});

test('405 for POST', async (t) => {
  stubSupabase(t);
  const res = fakeRes();
  await libraryState(fakeReq({ method: 'POST' }), res);
  assert.equal(res.statusCode, 405);
});

test('pages with Range headers and computes digest slugs', async (t) => {
  const page1 = Array.from({ length: 1000 }, (_, i) => ({
    paper_id: String(10000000 + i), pmid: String(10000000 + i), doi: `10.1000/x.${i}`,
    synced_to_vault: i % 2 === 0, vault_imported: false,
  }));
  const page2 = [
    { paper_id: '39012345', pmid: '39012345', doi: '10.1016/j.cmet.2026.03.016', synced_to_vault: true, vault_imported: true },
    { paper_id: '39012346', pmid: '39012346', doi: null, synced_to_vault: null, vault_imported: null },
    { paper_id: '10.1101/2026.01.01.123456', pmid: null, doi: '10.1101/2026.01.01.123456', synced_to_vault: false, vault_imported: false },
  ];
  const db = stubSupabase(t).on('GET', PAPERS, { status: 200, body: page1 }, { status: 200, body: page2 });

  const res = fakeRes();
  await libraryState(fakeReq({ method: 'GET' }), res);
  assert.equal(res.statusCode, 200);
  assert.equal(res.headers['cache-control'], 'no-store');
  assert.equal(res.body.total, 1003);
  assert.equal(res.body.rows.length, 1003);

  const calls = db.sent('GET', PAPERS);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].headers.Range, '0-999');
  assert.equal(calls[1].headers.Range, '1000-1999');
  assert.ok(calls[0].path.includes('order=paper_id.asc'));

  const byId = Object.fromEntries(res.body.rows.map((r) => [r.paper_id, r]));
  assert.deepEqual(byId['39012345'], {
    paper_id: '39012345', pmid: '39012345', doi: '10.1016/j.cmet.2026.03.016',
    digest_paper_id: '10-1016_j-cmet-2026-03-016', synced_to_vault: true, vault_imported: true,
  });
  assert.equal(byId['39012346'].digest_paper_id, 'pmid_39012346');
  assert.equal(byId['39012346'].synced_to_vault, false);
  assert.equal(byId['10.1101/2026.01.01.123456'].digest_paper_id, '10-1101_2026-01-01-123456');
});

test('stops on 416 at an exact page boundary', async (t) => {
  const page1 = Array.from({ length: 1000 }, (_, i) => ({ paper_id: String(i), pmid: String(i), doi: null }));
  const db = stubSupabase(t).on('GET', PAPERS, { status: 200, body: page1 }, { status: 416, body: '' });
  const res = fakeRes();
  await libraryState(fakeReq({ method: 'GET' }), res);
  assert.equal(res.statusCode, 200);
  assert.equal(res.body.total, 1000);
  assert.equal(db.sent('GET', PAPERS).length, 2);
});

test('502 when Supabase errors', async (t) => {
  stubSupabase(t).on('GET', PAPERS, { status: 500, body: { message: 'boom' } });
  const res = fakeRes();
  await libraryState(fakeReq({ method: 'GET' }), res);
  assert.equal(res.statusCode, 502);
});
