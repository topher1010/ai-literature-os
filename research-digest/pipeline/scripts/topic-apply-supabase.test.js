// Tests for topic-apply-supabase.js with a mocked
// Supabase client: happy path, crash before rename (row untouched, applied
// next run), crash after rename before ack (ack repaired), ack failure then
// retry, stale target, id collision, two accepted rows, env/test-path refusal,
// and the unavailable path. No network.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const topics = require('./topics');
// Frozen 11-topic example config (tests/fixtures/topics-golden.json). Tests
// read this, never your config/topics.json, so applying a topic does not
// change what they assert.
const GOLDEN_TOPICS = path.join(__dirname, '..', 'tests', 'fixtures', 'topics-golden.json');
const ta = require('./topic-apply');
const w = require('./topic-apply-supabase');

function fixture(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'apply-sb-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const topicsPath = path.join(dir, 'topics.json');
  fs.copyFileSync(GOLDEN_TOPICS, topicsPath);
  return { dir, topicsPath };
}

function addRow(over = {}) {
  const draft = { label: 'Tendon aging', promptLine: 'Tendon aging under loading; injury registries LOW.', searches: [{ label: 'Tendon aging', term: '"tendon"[tiab] AND (stiffness[tiab] OR loading[tiab]) AND (aging[tiab] OR older[tiab])' }] };
  return {
    id: over.id || 'a1b2c3d4-0000-0000-0000-000000000001', env: 'production', op_id: 'production:2026-11:add:tendon-aging', kind: 'add',
    topic_id: null, theme_key: 'tendon-aging', draft, draft_hash: w.draftHash(draft),
    base_config_version: topics.contentHash(topics.loadCanonical(GOLDEN_TOPICS)), target_topic_hash: null, trigger_pmids: ['1', '2', '3'],
    evidence: { weeklyVolume: 12 }, status: 'accepted', created_at: '2026-11-03T10:00:00Z', ...over,
  };
}

function fadeRow(doc, topicId = 'wearable-activity', over = {}) {
  const t = doc.topics.find(x => x.id === topicId);
  const draft = { label: t.label, promptLine: t.promptLine || null, searches: t.searches.map(s => ({ label: s.label, term: s.term })) };
  return {
    id: over.id || 'f1f1f1f1-0000-0000-0000-000000000002', env: 'production', op_id: `production:2026-11:fade:${topicId}`, kind: 'fade',
    topic_id: topicId, theme_key: null, draft, draft_hash: w.draftHash(draft), base_config_version: topics.contentHash(doc),
    target_topic_hash: topics.topicHash(t), trigger_pmids: [], evidence: {}, status: 'accepted', created_at: '2026-11-03T11:00:00Z', ...over,
  };
}

// Mocked client: records acks; `ackResponses` scripts each ack ([] = zero rows, Error = network).
function client({ rows = [], ackResponses = [] } = {}) {
  const acks = [];
  return {
    acks,
    accepted: async () => rows,
    ack: async (row, patch) => {
      acks.push({ id: row.id, patch });
      const r = ackResponses.length ? ackResponses.shift() : 'ok';
      if (r instanceof Error) throw r;
      return r === 'ok' ? [{ ...row, ...patch }] : r;
    },
  };
}

test('recheckRow: hash, parentheses, prompt line, collisions, fade target', () => {
  const doc = topics.loadCanonical(GOLDEN_TOPICS);
  assert.deepEqual(w.recheckRow(doc, addRow()), { ok: true });
  assert.match(w.recheckRow(doc, addRow({ draft_hash: 'nope' })).reason, /draft_hash/);
  const bad = addRow(); bad.draft = { ...bad.draft, searches: [{ label: 'X', term: '(a OR b' }] }; bad.draft_hash = w.draftHash(bad.draft);
  assert.match(w.recheckRow(doc, bad).reason, /unbalanced/);
  const noLine = addRow(); noLine.draft = { ...noLine.draft, promptLine: '' }; noLine.draft_hash = w.draftHash(noLine.draft);
  assert.match(w.recheckRow(doc, noLine).reason, /prompt line/);
  assert.match(w.recheckRow(doc, addRow({ theme_key: 'sarcopenia' })).reason, /already exists/);
  const coll = addRow(); coll.draft = { ...coll.draft, searches: [{ label: 'Sarcopenia', term: 'x' }] }; coll.draft_hash = w.draftHash(coll.draft);
  assert.match(w.recheckRow(doc, coll).reason, /search label "Sarcopenia"/);
  assert.deepEqual(w.recheckRow(doc, fadeRow(doc)), { ok: true });
  assert.match(w.recheckRow(doc, fadeRow(doc, 'wearable-activity', { target_topic_hash: 'stale' })).reason, /changed since validation/);
  assert.match(w.recheckRow(doc, fadeRow(doc, 'wearable-activity', { topic_id: 'gone' })).reason, /no longer exists/);
});

test('happy path: an accepted add is applied with the row id as opId and acknowledged applied', async (t) => {
  const { topicsPath } = fixture(t);
  const row = addRow();
  const c = client({ rows: [row] });
  const { results } = await w.processRows({ rows: [row], topicsPath, client: c, addTask: () => {}, now: new Date('2026-11-08T04:00:00Z') });
  assert.equal(results[0].outcome, 'applied');
  assert.equal(results[0].acked, true);
  assert.equal(c.acks[0].patch.status, 'applied');
  assert.equal(c.acks[0].patch.applied_at, '2026-11-08T04:00:00.000Z');
  const doc = topics.loadCanonical(topicsPath);
  const added = doc.topics.find(x => x.id === 'tendon-aging');
  assert.equal(added.origin, 'suggestion');
  assert.equal(added.history[0].opId, row.id);
  assert.equal(added.history[0].after, topics.contentHash(doc).slice(0, 12));
  assert.ok(topics.buildScoringPrompt(doc).includes('Tendon aging under loading'));
});

test('base_config_version may differ: an unrelated hand edit is preserved and the row still applies', async (t) => {
  const { topicsPath } = fixture(t);
  const doc = topics.loadCanonical(topicsPath);
  doc.topics[0].label = 'Sarcopenia (hand edited)';
  fs.writeFileSync(topicsPath, JSON.stringify(doc, null, 2));
  const row = addRow();   // base_config_version from the unedited file
  const c = client();
  const { results } = await w.processRows({ rows: [row], topicsPath, client: c, addTask: () => {} });
  assert.equal(results[0].outcome, 'applied');
  const after = topics.loadCanonical(topicsPath);
  assert.equal(after.topics[0].label, 'Sarcopenia (hand edited)');
  assert.ok(after.topics.some(x => x.id === 'tendon-aging'));
});

test('crash after rename, before ack: next run finds the opId in history and only repairs the ack', async (t) => {
  const { topicsPath } = fixture(t);
  const row = addRow();
  // Simulate: the file was written (apply ran) but the ack never happened.
  ta.applyToFile({ topicsPath, op: w.rowToOperation(row), opId: row.id, by: 'topic-suggestion' });
  const before = fs.readFileSync(topicsPath, 'utf8');
  const c = client();
  const { results } = await w.processRows({ rows: [row], topicsPath, client: c, addTask: () => {} });
  assert.equal(results[0].outcome, 'ack-repaired');
  assert.equal(c.acks[0].patch.status, 'applied');
  assert.equal(fs.readFileSync(topicsPath, 'utf8'), before, 'file untouched');
});

test('crash before rename: the file is unchanged and the row (still accepted) applies normally next run', async (t) => {
  const { topicsPath, dir } = fixture(t);
  const before = fs.readFileSync(topicsPath, 'utf8');
  // A leftover tmp from an interrupted write must not matter.
  fs.writeFileSync(path.join(dir, 'topics.json.tmp'), '{"partial":');
  assert.equal(fs.readFileSync(topicsPath, 'utf8'), before);
  const row = addRow();
  const c = client();
  const { results } = await w.processRows({ rows: [row], topicsPath, client: c, addTask: () => {} });
  assert.equal(results[0].outcome, 'applied');
  assert.ok(!fs.existsSync(path.join(dir, 'topics.json.tmp')), 'tmp replaced by the rename');
});

test('ack failure leaves the row accepted; the retry repairs the ack without re-applying', async (t) => {
  const { topicsPath } = fixture(t);
  const row = addRow();
  const c1 = client({ ackResponses: [new Error('Supabase PATCH: timeout after 30000 ms')] });
  const r1 = await w.processRows({ rows: [row], topicsPath, client: c1, addTask: () => {} });
  assert.equal(r1.results[0].outcome, 'applied');
  assert.equal(r1.results[0].acked, false);
  assert.match(r1.results[0].ackError, /timeout/);
  const c2 = client();
  const r2 = await w.processRows({ rows: [row], topicsPath, client: c2, addTask: () => {} });
  assert.equal(r2.results[0].outcome, 'ack-repaired');
  assert.equal(c2.acks[0].patch.status, 'applied');
  assert.equal(topics.loadCanonical(topicsPath).topics.filter(x => x.id === 'tendon-aging').length, 1);
});

test('stale target: a fade whose topic changed is acknowledged stale with the reason and creates a task', async (t) => {
  const { topicsPath } = fixture(t);
  const doc = topics.loadCanonical(topicsPath);
  const row = fadeRow(doc);
  // The search is rewritten by hand between the monthly run and Sunday.
  doc.topics.find(x => x.id === 'wearable-activity').searches[0].term = 'accelerometry[tiab] AND "gait speed"[tiab]';
  fs.writeFileSync(topicsPath, JSON.stringify(doc, null, 2));
  const tasks = [];
  const c = client();
  const { results } = await w.processRows({ rows: [row], topicsPath, client: c, addTask: (n) => tasks.push(n) });
  assert.equal(results[0].outcome, 'stale');
  assert.equal(c.acks[0].patch.status, 'stale');
  assert.match(c.acks[0].patch.error, /changed since validation/);
  assert.deepEqual(tasks, [`Research digest - topic apply stale (${row.id})`]);
  assert.equal(topics.loadCanonical(topicsPath).topics.find(x => x.id === 'wearable-activity').status, 'active', 'nothing overwritten');
});

test('id collision: an add whose topic id now exists is stale, not an overwrite', async (t) => {
  const { topicsPath } = fixture(t);
  const row = addRow();
  ta.applyToFile({ topicsPath, op: { kind: 'add', draft: { id: 'tendon-aging', label: 'Manual TA', promptLine: 'p', searches: [] } }, opId: 'manual-x', by: 'admin' });
  const c = client();
  const tasks = [];
  const { results } = await w.processRows({ rows: [row], topicsPath, client: c, addTask: (n) => tasks.push(n) });
  assert.equal(results[0].outcome, 'stale');
  assert.match(results[0].reason, /already exists/);
  assert.equal(topics.loadCanonical(topicsPath).topics.find(x => x.id === 'tendon-aging').label, 'Manual TA');
  assert.equal(tasks.length, 1);
});

test('two accepted rows apply in created_at order and accumulate; a fade follows an add', async (t) => {
  const { topicsPath } = fixture(t);
  const doc = topics.loadCanonical(topicsPath);
  const a = addRow({ id: 'aaaaaaaa-0000-0000-0000-000000000001' });
  const f = fadeRow(doc);
  const c = client();
  const { results } = await w.processRows({ rows: [a, f], topicsPath, client: c, addTask: () => {} });
  assert.deepEqual(results.map(r => r.outcome), ['applied', 'applied']);
  assert.equal(results[1].before, results[0].after, 'the fade starts from the add\'s result');
  const after = topics.loadCanonical(topicsPath);
  assert.ok(after.topics.some(x => x.id === 'tendon-aging'));
  assert.equal(after.topics.find(x => x.id === 'wearable-activity').status, 'fading');
  assert.equal(topics.buildPubmedSearches(after).length, 14);
  assert.ok(topics.buildScoringPrompt(after).includes(after.fadingHeading));
});

test('a failed apply (validation) is acknowledged failed with the error and creates a task', async (t) => {
  const { topicsPath } = fixture(t);
  const row = addRow();
  row.draft = { ...row.draft, searches: [{ label: 'Bad id', term: 'x[tiab]' }] };
  row.theme_key = 'Has Spaces';   // passes recheck, fails topics.js validation on id characters
  row.draft_hash = w.draftHash(row.draft);
  const tasks = [];
  const c = client();
  const { results } = await w.processRows({ rows: [row], topicsPath, client: c, addTask: (n) => tasks.push(n) });
  assert.equal(results[0].outcome, 'failed');
  assert.equal(c.acks[0].patch.status, 'failed');
  assert.match(c.acks[0].patch.error, /id must match/);
  assert.deepEqual(tasks, [`Research digest - topic apply failed (${row.id})`]);
  assert.equal(topics.loadCanonical(topicsPath).topics.length, 11);
});

test('main: non-canonical --topics is refused without --env test --suggestion-id; accepted otherwise; unavailable never throws', async (t) => {
  const { topicsPath } = fixture(t);
  const logs = [];
  const log = m => logs.push(m);
  const out = [];
  const origLog = console.log; console.log = (m) => out.push(m); t.after(() => { console.log = origLog; });
  assert.equal(await w.main({ argv: ['node', 'x', '--from-supabase', '--topics', topicsPath], topicsPath, client: client(), addTask: () => {}, log }), 2);
  assert.match(logs.at(-1), /refused/);
  const row = addRow({ env: 'test' });
  const c = client({ rows: [row] });
  assert.equal(await w.main({ argv: ['node', 'x', '--from-supabase', '--env', 'test', '--suggestion-id', row.id, '--topics', topicsPath], topicsPath, client: c, addTask: () => {}, log }), 0);
  assert.equal(c.acks.length, 1);
  assert.ok(topics.loadCanonical(topicsPath).topics.some(x => x.id === 'tendon-aging'));
  // Production worker against the canonical path with Supabase down: task + exit 0, nothing applied.
  const tasks = [];
  const down = { accepted: async () => { throw new Error('Supabase GET /rest/v1/topic_suggestions: timeout after 30000 ms'); }, ack: async () => { throw new Error('never'); } };
  assert.equal(await w.main({ argv: ['node', 'x', '--from-supabase'], topicsPath: topics.CONFIG_PATH, client: down, addTask: (n) => tasks.push(n), log }), 0);
  assert.deepEqual(tasks, ['Research digest - topic apply unavailable']);
  assert.match(out.at(-1), /"unavailable"/);
});

test('the production worker only ever asks for env = production, status = accepted', () => {
  // makeClient builds the filter from the env argument; assert on the path shape.
  process.env.SUPABASE_URL = process.env.SUPABASE_URL || 'https://stub.supabase.co';
  process.env.SUPABASE_SERVICE_KEY = process.env.SUPABASE_SERVICE_KEY || 'k';
  const https = require('https');
  const orig = https.request;
  let seenPath = null;
  https.request = (opts) => { seenPath = opts.path; const e = new (require('events').EventEmitter)(); e.end = () => setImmediate(() => e.emit('error', new Error('stub'))); e.write = () => {}; e.setTimeout = () => {}; return e; };
  try {
    const c = w.makeClient();
    return c.accepted('production').catch(() => {
      assert.match(seenPath, /env=eq\.production/);
      assert.match(seenPath, /status=eq\.accepted/);
      assert.match(seenPath, /order=created_at\.asc/);
    });
  } finally {
    https.request = orig;
  }
});

void crypto;

// Regression: a weekly run once missed the topic its own Step 0 had just
// applied. Loading the apply worker pulled in score-papers through
// topic-check, and score-papers snapshots topics.json into $DIGEST_RUN_DIR at
// load time, so the run's snapshot was the pre-apply file. The worker must
// load without writing any snapshot, even with DIGEST_RUN_DIR set.
test('loading the apply worker never snapshots topics.json into the run dir', (t) => {
  const { spawnSync } = require('child_process');
  const runDir = fs.mkdtempSync(path.join(os.tmpdir(), 'apply-sb-run-'));
  t.after(() => fs.rmSync(runDir, { recursive: true, force: true }));
  const r = spawnSync(process.execPath, ['-e', "require('./topic-apply-supabase'); require('./topic-apply');"], {
    cwd: __dirname, encoding: 'utf8',
    env: { ...process.env, DIGEST_RUN_DIR: runDir, DIGEST_TOPICS_FILE: GOLDEN_TOPICS },
  });
  assert.equal(r.status, 0, r.stderr);
  assert.deepEqual(fs.readdirSync(runDir), [], 'no topics.json snapshot written by Step 0');
});
