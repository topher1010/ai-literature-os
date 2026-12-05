// Tests for topic-apply.js: operations, idempotent
// opIds, collisions, the no-prompt-line rule, atomic writes with recomputable
// hashes, serialized CLI writers under flock, and the one-configuration-per-run
// integration fixture (apply twice, then poll and score read the snapshot).
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn, spawnSync } = require('child_process');

const topics = require('./topics');
// Frozen 11-topic example config (tests/fixtures/topics-golden.json). Tests
// read this, never your config/topics.json, so applying a topic does not
// change what they assert.
const GOLDEN_TOPICS = path.join(__dirname, '..', 'tests', 'fixtures', 'topics-golden.json');
const ta = require('./topic-apply');

const SCRIPT = path.join(__dirname, 'topic-apply.js');

function fixture(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'topic-apply-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const topicsPath = path.join(dir, 'topics.json');
  fs.copyFileSync(GOLDEN_TOPICS, topicsPath);
  return { dir, topicsPath };
}

const DRAFT_A = { id: 'tendon-aging', label: 'Tendon aging', promptLine: 'Tendon stiffness and tendon adaptation to loading in aging.', searches: [{ label: 'Tendon aging', term: '"tendon"[tiab] AND (stiffness[tiab] OR loading[tiab]) AND (aging[tiab] OR older[tiab])' }] };
const DRAFT_B = { id: 'balance-training', label: 'Balance training', promptLine: 'Balance training and fall prevention in older adults.', searches: [{ label: 'Balance training', term: '"balance training"[tiab] OR "fall prevention"[tiab]' }] };

test('applyOperation: add appends with fresh search orders; fade/retire/reactivate change status; edit replaces fields', () => {
  const doc = topics.loadCanonical(GOLDEN_TOPICS);
  const a = ta.applyOperation(doc, { kind: 'add', draft: DRAFT_A });
  assert.equal(a.topicId, 'tendon-aging');
  assert.equal(a.doc.topics.length, doc.topics.length + 1);
  assert.equal(a.doc.topics.at(-1).searches[0].order, 14);
  assert.equal(doc.topics.length, 11, 'input not mutated');
  const f = ta.applyOperation(a.doc, { kind: 'fade', topic: 'tendon-aging' });
  assert.equal(f.doc.topics.at(-1).status, 'fading');
  assert.equal(f.change, 'status active -> fading');
  const r = ta.applyOperation(f.doc, { kind: 'retire', topic: 'tendon-aging' });
  assert.equal(r.doc.topics.at(-1).status, 'retired');
  const re = ta.applyOperation(r.doc, { kind: 'reactivate', topic: 'tendon-aging' });
  assert.equal(re.doc.topics.at(-1).status, 'active');
  const e = ta.applyOperation(re.doc, { kind: 'edit', topic: 'tendon-aging', patch: { label: 'TA', searches: [{ label: 'Tendon aging', term: 'new[tiab]' }, { label: 'Tendon stiffness', term: 'q[tiab]' }] } });
  const et = e.doc.topics.at(-1);
  assert.equal(et.label, 'TA');
  assert.deepEqual(et.searches.map(s => [s.label, s.order]), [['Tendon aging', 14], ['Tendon stiffness', 15]], 'kept order for the existing label, new order for the new one');
  assert.throws(() => ta.applyOperation(doc, { kind: 'fade', topic: 'nope' }), /does not exist/);
  assert.throws(() => ta.applyOperation(doc, { kind: 'bogus' }), /unknown operation/);
});

test('applyOperation: id and search-label collisions are refused', () => {
  const doc = topics.loadCanonical(GOLDEN_TOPICS);
  assert.throws(() => ta.applyOperation(doc, { kind: 'add', draft: { ...DRAFT_A, id: 'sarcopenia' } }), /already exists/);
  assert.throws(() => ta.applyOperation(doc, { kind: 'add', draft: { ...DRAFT_A, searches: [{ label: 'Sarcopenia', term: 'x' }] } }), /search label "Sarcopenia" already exists/);
  assert.throws(() => ta.applyOperation(doc, { kind: 'edit', topic: 'sarcopenia', patch: { searches: [{ label: 'Resistance training in older adults', term: 'x' }] } }), /another topic/);
});

test('applyToFile: writes atomically, records history with recomputable hashes, consecutive applies accumulate', (t) => {
  const { dir, topicsPath } = fixture(t);
  const r1 = ta.applyToFile({ topicsPath, op: { kind: 'add', draft: DRAFT_A }, opId: 'op-a', by: 'test', date: '2026-10-30' });
  assert.equal(r1.status, 'applied');
  const after1 = topics.loadCanonical(topicsPath);
  assert.equal(topics.contentHash(after1).slice(0, 12), r1.after, 'after is recomputable from the written file');
  const h = after1.topics.at(-1).history[0];
  assert.deepEqual(Object.keys(h).sort(), ['after', 'before', 'by', 'change', 'date', 'opId']);
  assert.equal(h.opId, 'op-a');
  assert.equal(h.before, r1.before);
  assert.equal(h.after, r1.after);
  assert.notEqual(h.before, h.after);
  assert.match(h.change, /added topic "Tendon aging" \(1 search, prompt line\)/);

  const r2 = ta.applyToFile({ topicsPath, op: { kind: 'add', draft: DRAFT_B }, opId: 'op-b', by: 'test' });
  assert.equal(r2.before, r1.after, 'B starts from A\'s result');
  const after2 = topics.loadCanonical(topicsPath);
  assert.deepEqual(after2.topics.slice(-2).map(x => x.id), ['tendon-aging', 'balance-training'], '[seed, A, B]');
  assert.deepEqual(fs.readdirSync(dir), ['topics.json'], 'no tmp file left behind');
});

test('applyToFile: an opId already in history is a no-op that reports already-applied', (t) => {
  const { topicsPath } = fixture(t);
  ta.applyToFile({ topicsPath, op: { kind: 'add', draft: DRAFT_A }, opId: 'op-a' });
  const before = fs.readFileSync(topicsPath, 'utf8');
  const again = ta.applyToFile({ topicsPath, op: { kind: 'add', draft: DRAFT_A }, opId: 'op-a' });
  assert.equal(again.status, 'already-applied');
  assert.equal(fs.readFileSync(topicsPath, 'utf8'), before);
  // A different opId for the same draft is a real second attempt and collides.
  assert.throws(() => ta.applyToFile({ topicsPath, op: { kind: 'add', draft: DRAFT_A }, opId: 'op-a2' }), /already exists/);
});

test('applyToFile: active topic with searches and no prompt line is refused unless force', (t) => {
  const { topicsPath } = fixture(t);
  const draft = { id: 'bare', label: 'Bare search', searches: [{ label: 'Bare', term: 'bare[tiab]' }] };
  assert.throws(() => ta.applyToFile({ topicsPath, op: { kind: 'add', draft }, opId: 'op-bare' }), /has searches but no promptLine/);
  assert.equal(topics.loadCanonical(topicsPath).topics.length, 11, 'nothing written');
  const r = ta.applyToFile({ topicsPath, op: { kind: 'add', draft, force: true }, opId: 'op-bare' });
  assert.equal(r.status, 'applied');
  assert.equal(topics.loadCanonical(topicsPath).topics.at(-1).allowNoPromptLine, true);
  // Removing the prompt line from an existing active topic with searches is refused too.
  assert.throws(() => ta.applyToFile({ topicsPath, op: { kind: 'edit', topic: 'sarcopenia', patch: { promptLine: null } }, opId: 'op-strip' }), /no promptLine/);
});

test('applyToFile: dry run returns the would-be document and writes nothing', (t) => {
  const { topicsPath } = fixture(t);
  const before = fs.readFileSync(topicsPath, 'utf8');
  const r = ta.applyToFile({ topicsPath, op: { kind: 'fade', topic: 'wearable-activity' }, opId: 'op-dry', dryRun: true });
  assert.equal(r.status, 'dry-run');
  assert.equal(r.doc.topics.find(x => x.id === 'wearable-activity').status, 'fading');
  assert.equal(fs.readFileSync(topicsPath, 'utf8'), before);
});

test('CLI: two concurrent adds serialize under flock and both land', async (t) => {
  const { dir, topicsPath } = fixture(t);
  const da = path.join(dir, 'a.json'), db = path.join(dir, 'b.json');
  fs.writeFileSync(da, JSON.stringify(DRAFT_A));
  fs.writeFileSync(db, JSON.stringify(DRAFT_B));
  const run = (draft, opId) => new Promise(resolve => {
    const p = spawn(process.execPath, [SCRIPT, 'add', '--draft', draft, '--op-id', opId, '--by', 'test', '--topics', topicsPath], { env: { ...process.env, DIGEST_RUN_DIR: '' } });
    let out = '', err = '';
    p.stdout.on('data', d => out += d);
    p.stderr.on('data', d => err += d);
    p.on('close', code => resolve({ code, out, err }));
  });
  const [ra, rb] = await Promise.all([run(da, 'cli-a'), run(db, 'cli-b')]);
  assert.equal(ra.code, 0, ra.err);
  assert.equal(rb.code, 0, rb.err);
  const doc = topics.loadCanonical(topicsPath);
  assert.deepEqual(doc.topics.slice(-2).map(x => x.id).sort(), ['balance-training', 'tendon-aging']);
  const [first, second] = doc.topics.slice(-2).sort((x, y) => x.history[0].after.localeCompare(y.history[0].after));
  void first; void second;
  const chain = doc.topics.slice(-2).map(x => x.history[0]);
  assert.ok(chain.some(h => h.before === chain.find(o => o !== h).after), 'one apply started from the other\'s result');
  assert.equal(fs.existsSync(`${topicsPath}.lock`), true, 'lock file created next to a non-canonical topics path');
  // Repeating one opId through the CLI is a no-op.
  const again = spawnSync(process.execPath, [SCRIPT, 'add', '--draft', da, '--op-id', 'cli-a', '--topics', topicsPath], { encoding: 'utf8' });
  assert.equal(again.status, 0);
  assert.match(again.stdout, /already-applied/);
});

test('CLI: usage errors exit 2, unknown topic exits 1', () => {
  const r = spawnSync(process.execPath, [SCRIPT], { encoding: 'utf8' });
  assert.equal(r.status, 2);
  const r2 = spawnSync(process.execPath, [SCRIPT, 'fade', '--topic', 'nope', '--topics', GOLDEN_TOPICS, '--dry-run'], { encoding: 'utf8' });
  assert.equal(r2.status, 1);
  assert.match(r2.stderr, /unknown-topic/);
});

// Integration fixture: DIGEST_RUN_DIR set, two accepted additions
// applied (writer path), then poll and score (consumer path): both additions are
// in the canonical file and in the run snapshot.
test('integration: apply A then B, then consumers snapshot a file containing both', (t) => {
  const { dir, topicsPath } = fixture(t);
  const runDir = path.join(dir, 'run');
  fs.mkdirSync(runDir);
  ta.applyToFile({ topicsPath, op: { kind: 'add', draft: DRAFT_A }, opId: 's-a' });
  ta.applyToFile({ topicsPath, op: { kind: 'add', draft: DRAFT_B }, opId: 's-b' });
  const canonical = topics.loadCanonical(topicsPath);
  assert.deepEqual(canonical.topics.slice(-2).map(x => x.id), ['tendon-aging', 'balance-training']);
  const poll = topics.loadForRun({ configPath: topicsPath, runDir });
  const score = topics.loadForRun({ configPath: topicsPath, runDir });
  assert.equal(poll.__source, path.join(runDir, 'topics.json'));
  assert.deepEqual(score.topics.slice(-2).map(x => x.id), ['tendon-aging', 'balance-training']);
  assert.equal(topics.buildPubmedSearches(score).length, 15);
  assert.ok(topics.buildScoringPrompt(score).includes('Balance training and fall prevention in older adults.'));
  assert.equal(topics.contentHash(score), topics.contentHash(canonical));
  // A later writer still reads the canonical file, never the snapshot.
  ta.applyToFile({ topicsPath, op: { kind: 'fade', topic: 'tendon-aging' }, opId: 's-c' });
  assert.equal(topics.loadCanonical(topicsPath).topics.find(x => x.id === 'tendon-aging').status, 'fading');
  assert.equal(topics.loadForRun({ configPath: topicsPath, runDir }).topics.find(x => x.id === 'tendon-aging').status, 'active', 'snapshot unchanged within the run');
});
