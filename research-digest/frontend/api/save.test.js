'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { stubSupabase, fakeReq, fakeRes } = require('./_lib/test-helpers');
const save = require('./save');

const OP = '7b5e4c2a-1111-4ccc-9ddd-000000000001';
const EXACT = /^\/rest\/v1\/papers\?select=.*&or=/;
const BY_DOI = /^\/rest\/v1\/papers\?select=.*&doi=ilike\./;
const PATCH = /^\/rest\/v1\/papers\?paper_id=eq\./;
const INSERT = /^\/rest\/v1\/papers$/;
const EVENTS = '/rest/v1/save_events';
const DIGEST = '/rest/v1/digest_papers';

const digestPmid = {
  paper_id: '10-1016_j-cmet-2026-03-016',
  pmid: '39012345',
  doi: '10.1016/j.cmet.2026.03.016',
  title: 'Satellite cell decline in aged muscle',
  authors: ['A Author', 'B Author'],
  journal: 'Cell Metab',
  pub_date: '2026-03-01',
  abstract: 'abs',
  ai_summary: 'sum',
  why_it_matters: 'why',
  full_summary: null,
  sonnet_relevance: 4.7,
  sonnet_surprise: 3.0,
  sonnet_combined: 4.2,
  batch: '2026-10-11',
};
const digestDoiOnly = {
  ...digestPmid,
  paper_id: '10-1101_2026-01-01-123456',
  pmid: null,
  doi: '10.1101/2026.01.01.123456',
};

function body(digest, extra = {}) {
  return { paper_id: digest.paper_id, op_id: OP, ui: { cutoff: 4.5, expander_open: false }, ...extra };
}

async function run(digest, extra) {
  const res = fakeRes();
  await save(fakeReq({ body: body(digest, extra) }), res);
  return res;
}

test('401 without cookie; no DB calls', async (t) => {
  const db = stubSupabase(t);
  const res = fakeRes();
  await save(fakeReq({ body: body(digestPmid), admin: false }), res);
  assert.equal(res.statusCode, 401);
  assert.equal(db.calls.length, 0);
});

test('400 on bad op_id', async (t) => {
  const db = stubSupabase(t);
  const res = fakeRes();
  await save(fakeReq({ body: { paper_id: 'x', op_id: 'nope' } }), res);
  assert.equal(res.statusCode, 400);
  assert.equal(db.calls.length, 0);
});

test('404 for unknown digest slug', async (t) => {
  const db = stubSupabase(t).on('GET', DIGEST, { status: 200, body: [] });
  const res = await run(digestPmid);
  assert.equal(res.statusCode, 404);
  assert.equal(db.sent('POST', INSERT).length, 0);
});

test('new save inserts a queued row and logs a newly_saved event', async (t) => {
  const inserted = { paper_id: '39012345', pmid: '39012345', doi: digestPmid.doi, synced_to_vault: true, vault_imported: false };
  const db = stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestPmid] })
    .on('GET', EXACT, { status: 200, body: [] })
    .on('GET', BY_DOI, { status: 200, body: [] })
    .on('POST', INSERT, { status: 201, body: [inserted] })
    .on('POST', EVENTS, { status: 201, body: '' });

  const res = await run(digestPmid);
  assert.equal(res.statusCode, 200);
  assert.deepEqual(res.body, { library_id: '39012345', state: 'queued' });

  const ins = db.sent('POST', INSERT)[0];
  assert.equal(ins.headers.Prefer, 'return=representation');
  assert.equal(ins.body.paper_id, '39012345');
  assert.equal(ins.body.synced_to_vault, true);
  assert.equal(ins.body.vault_imported, false);
  assert.equal(ins.body.status, 'selected');
  assert.equal(ins.body.relevance_score, 4.7);
  assert.equal(ins.body.authors, 'A Author, B Author');
  assert.ok(!ins.path.includes('on_conflict'));
  assert.equal(db.sent('PATCH', PATCH).length, 0);

  const ev = db.sent('POST', EVENTS)[0].body;
  assert.deepEqual(ev, {
    op_id: OP, paper_id: digestPmid.paper_id, library_id: '39012345',
    batch: '2026-10-11', cutoff: 4.5, expander_open: false, newly_saved: true,
  });
});

test('repeat on an unqueued row PATCHes only synced_to_vault', async (t) => {
  const existing = { paper_id: '39012345', pmid: '39012345', doi: digestPmid.doi, synced_to_vault: false, vault_imported: false };
  const db = stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestPmid] })
    .on('GET', EXACT, { status: 200, body: [existing] })
    .on('GET', BY_DOI, { status: 200, body: [existing] })
    .on('PATCH', PATCH, { status: 200, body: [{ ...existing, synced_to_vault: true }] })
    .on('POST', EVENTS, { status: 201, body: '' });

  const res = await run(digestPmid);
  assert.equal(res.statusCode, 200);
  assert.deepEqual(res.body, { library_id: '39012345', state: 'queued' });
  assert.equal(db.sent('POST', INSERT).length, 0);
  const patch = db.sent('PATCH', PATCH)[0];
  assert.deepEqual(patch.body, { synced_to_vault: true });
  assert.ok(patch.path.includes('paper_id=eq.39012345'));
  assert.equal(db.sent('POST', EVENTS)[0].body.newly_saved, false);
});

test('repeat on an imported row keeps vault_imported and reports imported', async (t) => {
  const existing = { paper_id: '39012345', pmid: '39012345', doi: digestPmid.doi, synced_to_vault: true, vault_imported: true };
  const db = stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestPmid] })
    .on('GET', EXACT, { status: 200, body: [existing] })
    .on('GET', BY_DOI, { status: 200, body: [existing] })
    .on('PATCH', PATCH, { status: 200, body: [existing] })
    .on('POST', EVENTS, { status: 201, body: '' });

  const res = await run(digestPmid);
  assert.deepEqual(res.body, { library_id: '39012345', state: 'imported' });
  const patch = db.sent('PATCH', PATCH)[0];
  assert.deepEqual(Object.keys(patch.body), ['synced_to_vault']);
});

test('DOI-only paper is inserted with the raw DOI as library id', async (t) => {
  const inserted = { paper_id: digestDoiOnly.doi, pmid: null, doi: digestDoiOnly.doi, synced_to_vault: true, vault_imported: false };
  const db = stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestDoiOnly] })
    .on('GET', EXACT, { status: 200, body: [] })
    .on('GET', BY_DOI, { status: 200, body: [] })
    .on('POST', INSERT, { status: 201, body: [inserted] })
    .on('POST', EVENTS, { status: 201, body: '' });

  const res = await run(digestDoiOnly);
  assert.deepEqual(res.body, { library_id: digestDoiOnly.doi, state: 'queued' });
  const exact = db.sent('GET', EXACT)[0];
  assert.ok(!exact.path.includes('pmid.eq'), 'no pmid clause for a DOI-only paper');
  assert.ok(db.sent('GET', BY_DOI)[0].path.includes('doi=ilike.*10.1101%2F2026.01.01.123456'));
  assert.equal(db.sent('POST', INSERT)[0].body.pmid, null);
});

test('library row keyed by PMID resolves from a DOI-slug digest row (no insert)', async (t) => {
  const existing = { paper_id: '39012345', pmid: '39012345', doi: 'https://doi.org/10.1016/J.CMET.2026.03.016', synced_to_vault: false, vault_imported: false };
  const db = stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestPmid] })
    .on('GET', EXACT, { status: 200, body: [existing] })
    .on('GET', BY_DOI, { status: 200, body: [existing] })
    .on('PATCH', PATCH, { status: 200, body: [{ ...existing, synced_to_vault: true }] })
    .on('POST', EVENTS, { status: 201, body: '' });

  const res = await run(digestPmid);
  assert.equal(res.statusCode, 200);
  assert.equal(res.body.library_id, '39012345');
  const exact = db.sent('GET', EXACT)[0];
  assert.ok(exact.path.includes('pmid.eq.%2239012345%22'));
  assert.ok(exact.path.includes('paper_id.eq.%2210-1016_j-cmet-2026-03-016%22'));
  assert.equal(db.sent('POST', INSERT).length, 0);
});

test('PMID and DOI resolving to different rows returns 409 with both ids and writes nothing', async (t) => {
  const byPmid = { paper_id: '39012345', pmid: '39012345', doi: '10.9999/other', synced_to_vault: false, vault_imported: false };
  const byDoi = { paper_id: digestPmid.doi, pmid: null, doi: digestPmid.doi, synced_to_vault: true, vault_imported: false };
  const db = stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestPmid] })
    .on('GET', EXACT, { status: 200, body: [byPmid] })
    .on('GET', BY_DOI, { status: 200, body: [byDoi] });

  const res = await run(digestPmid);
  assert.equal(res.statusCode, 409);
  assert.deepEqual(res.body.candidates.sort(), ['10.1016/j.cmet.2026.03.016', '39012345']);
  assert.equal(db.sent('POST', INSERT).length, 0);
  assert.equal(db.sent('PATCH', PATCH).length, 0);
  assert.equal(db.sent('POST', EVENTS).length, 0);
});

test('concurrent double-click yields one row and one event', async (t) => {
  const libRow = { paper_id: digestDoiOnly.doi, pmid: null, doi: digestDoiOnly.doi, synced_to_vault: true, vault_imported: false };
  const db = stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestDoiOnly] }, { status: 200, body: [digestDoiOnly] })
    // resolve A, resolve B (both miss), B re-resolves after its 409 (hit)
    .on('GET', EXACT, { status: 200, body: [] }, { status: 200, body: [] }, { status: 200, body: [libRow] })
    .on('GET', BY_DOI, { status: 200, body: [] }, { status: 200, body: [] }, { status: 200, body: [libRow] })
    // first insert wins; second collides on the unique index
    .on('POST', INSERT, { status: 201, body: [libRow] }, { status: 409, body: { code: '23505', message: 'duplicate key' } })
    .on('PATCH', PATCH, { status: 200, body: [libRow] })
    // same op_id: the second event collapses on save_events.op_id unique
    .on('POST', EVENTS, { status: 201, body: '' }, { status: 409, body: { code: '23505' } });

  const [r1, r2] = [fakeRes(), fakeRes()];
  await Promise.all([
    save(fakeReq({ body: body(digestDoiOnly) }), r1),
    save(fakeReq({ body: body(digestDoiOnly) }), r2),
  ]);

  for (const r of [r1, r2]) {
    assert.equal(r.statusCode, 200);
    assert.deepEqual(r.body, { library_id: libRow.paper_id, state: 'queued' });
  }
  assert.equal(db.sent('POST', INSERT).length, 2);
  assert.equal(db.sent('PATCH', PATCH).length, 1);
  assert.deepEqual(db.sent('PATCH', PATCH)[0].body, { synced_to_vault: true });
  const events = db.sent('POST', EVENTS);
  assert.equal(events.length, 2);
  assert.ok(events.every((e) => e.body.op_id === OP));
  assert.deepEqual(events.map((e) => e.body.newly_saved).sort(), [false, true]);
});

test('event insert failure does not change the response', async (t) => {
  const inserted = { paper_id: '39012345', pmid: '39012345', doi: digestPmid.doi, synced_to_vault: true, vault_imported: false };
  stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestPmid] })
    .on('GET', EXACT, { status: 200, body: [] })
    .on('GET', BY_DOI, { status: 200, body: [] })
    .on('POST', INSERT, { status: 201, body: [inserted] })
    .on('POST', EVENTS, { status: 500, body: { message: 'boom' } });

  const res = await run(digestPmid);
  assert.equal(res.statusCode, 200);
  assert.deepEqual(res.body, { library_id: '39012345', state: 'queued' });
});

test('event insert network error does not change the response', async (t) => {
  const inserted = { paper_id: '39012345', pmid: '39012345', doi: digestPmid.doi, synced_to_vault: true, vault_imported: false };
  stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestPmid] })
    .on('GET', EXACT, { status: 200, body: [] })
    .on('GET', BY_DOI, { status: 200, body: [] })
    .on('POST', INSERT, { status: 201, body: [inserted] });
  // EVENTS left unscripted → the stub emits a request error.

  const res = await run(digestPmid);
  assert.equal(res.statusCode, 200);
  assert.deepEqual(res.body, { library_id: '39012345', state: 'queued' });
});

test('legacy library row keyed by raw DOI with doi = NULL resolves without insert (Codex bug 1)', async (t) => {
  const legacy = { paper_id: digestDoiOnly.doi, pmid: null, doi: null, synced_to_vault: false, vault_imported: false };
  const db = stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [digestDoiOnly] })
    .on('GET', EXACT, { status: 200, body: [legacy] })
    .on('GET', BY_DOI, { status: 200, body: [] })
    .on('PATCH', PATCH, { status: 200, body: [{ ...legacy, synced_to_vault: true }] })
    .on('POST', EVENTS, { status: 201, body: '' });
  const res = await run(digestDoiOnly);
  assert.equal(res.statusCode, 200);
  assert.deepEqual(res.body, { library_id: digestDoiOnly.doi, state: 'queued' });
  assert.equal(db.sent('POST', INSERT).length, 0);
  assert.ok(db.sent('GET', EXACT)[0].path.includes(encodeURIComponent('paper_id.eq."' + digestDoiOnly.doi + '"')));
});

test('a DOI containing * skips the ilike query and strips a resolver prefix on insert', async (t) => {
  const weird = { ...digestDoiOnly, paper_id: 'x', doi: 'https://doi.org/10.1101/2026.01.01.12*3' };
  const inserted = { paper_id: '10.1101/2026.01.01.12*3', pmid: null, doi: '10.1101/2026.01.01.12*3', synced_to_vault: true, vault_imported: false };
  const db = stubSupabase(t)
    .on('GET', DIGEST, { status: 200, body: [weird] })
    .on('GET', EXACT, { status: 200, body: [] })
    .on('POST', INSERT, { status: 201, body: [inserted] })
    .on('POST', EVENTS, { status: 201, body: '' });
  const res = await run(weird);
  assert.equal(res.statusCode, 200);
  assert.equal(db.sent('GET', BY_DOI).length, 0);
  assert.equal(db.sent('POST', INSERT)[0].body.doi, '10.1101/2026.01.01.12*3');
  assert.equal(db.sent('POST', INSERT)[0].body.paper_id, '10.1101/2026.01.01.12*3');
});

