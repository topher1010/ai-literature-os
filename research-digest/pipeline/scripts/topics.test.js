// Tests for topics.js: the golden render test against frozen fixtures, the
// fail-closed loader, and the one-configuration-per-run snapshot. Nothing here
// touches the network.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const topics = require('./topics');

const PIPELINE = path.resolve(__dirname, '..');
const FIXTURES = path.join(PIPELINE, 'tests', 'fixtures');
// Frozen 11-topic example config (a copy of config/topics.example.json as
// shipped). The golden fixtures were rendered from it. Tests read this, never
// your config/topics.json, which changes whenever a topic is applied.
const GOLDEN_TOPICS = path.join(FIXTURES, 'topics-golden.json');
const sha = s => crypto.createHash('sha256').update(s).digest('hex');

// Hashes of the frozen renders. If these change, something changed how the
// prompt or the search set is rendered; that is a scoring or discovery change,
// not a refactor. Regenerate the fixtures only on purpose.
const GOLDEN = {
  scoringPrompt: '6e806c59914e',
  pubmedSearches: 'f76e0ae1d196',
  topicsContent: '1215326b1f40',
};

function tmpdir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'topics-test-'));
}

function writeDoc(dir, doc, name = 'topics.json') {
  const file = path.join(dir, name);
  fs.writeFileSync(file, typeof doc === 'string' ? doc : JSON.stringify(doc, null, 2));
  return file;
}

function canonicalDoc() {
  return JSON.parse(fs.readFileSync(GOLDEN_TOPICS, 'utf8'));
}

// ── Golden test ──────────────────────────────────────────────────────────────

test('golden: the rendered prompt and search set are byte-identical to the frozen fixtures', () => {
  const doc = topics.loadCanonical(GOLDEN_TOPICS);
  const prompt = topics.buildScoringPrompt(doc);
  const searches = topics.buildPubmedSearches(doc);
  const goldenPrompt = fs.readFileSync(path.join(FIXTURES, 'golden-scoring-prompt.txt'), 'utf8');
  const goldenSearches = JSON.parse(fs.readFileSync(path.join(FIXTURES, 'golden-pubmed-searches.json'), 'utf8'));
  assert.equal(prompt, goldenPrompt);
  assert.deepEqual(searches, goldenSearches);
  assert.equal(JSON.stringify(searches), JSON.stringify(goldenSearches));
  assert.equal(searches.length, 13);
  // Serialized objects keep {label, term} only, in that key order.
  for (const s of searches) assert.deepEqual(Object.keys(s), ['label', 'term']);
});

test('golden: the fixtures themselves carry the recorded hashes', () => {
  const goldenPrompt = fs.readFileSync(path.join(FIXTURES, 'golden-scoring-prompt.txt'), 'utf8');
  const goldenSearches = fs.readFileSync(path.join(FIXTURES, 'golden-pubmed-searches.json'), 'utf8');
  assert.equal(sha(goldenPrompt).slice(0, 12), GOLDEN.scoringPrompt);
  assert.equal(sha(JSON.stringify(JSON.parse(goldenSearches))).slice(0, 12), GOLDEN.pubmedSearches);
});

test('golden: the frozen topics file carries its recorded content hash', () => {
  assert.equal(topics.contentHash(topics.loadCanonical(GOLDEN_TOPICS)).slice(0, 12), GOLDEN.topicsContent);
});

test('the shipped example topics file validates and renders', () => {
  const doc = topics.loadCanonical(topics.EXAMPLE_PATH);
  assert.ok(topics.buildScoringPrompt(doc).includes('FOCUS AREAS:'));
  assert.ok(topics.buildPubmedSearches(doc).length > 0);
});

test('consumers: the modules render exactly what topics.js renders from the file they loaded', () => {
  const sp = require('./score-papers');
  const pj = require('./poll-journals');
  assert.equal(sp.SCORING_PROMPT, topics.buildScoringPrompt(sp.TOPICS));
  assert.deepEqual(pj.PUBMED_SEARCHES, topics.buildPubmedSearches(pj.TOPICS));
  assert.equal(topics.discoveryVersion(), topics.discoveryVersion(pj.PUBMED_SEARCHES, pj.JOURNAL_SWEEPS));
  assert.equal(topics.scoringVersion(), topics.scoringVersion(sp.SCORING_PROMPT, sp.CONFIG));
});

test('loadCanonical on a missing default file says to copy the example', (t) => {
  const dir = tmpdir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  assert.throws(() => topics.loadCanonical(path.join(dir, 'missing.json')), /cannot read/);
});

test('ordering: bullets follow topics[] order, searches follow integer order across topics', () => {
  const doc = {
    version: 1, researcherHeader: 'RESEARCHER: X.', calibrationHead: ['h'], calibrationTail: ['t'], fadingHeading: 'Lower:',
    topics: [
      { id: 'a', label: 'A', status: 'active', promptLine: 'A line', searches: [{ label: 'a2', term: 'a2[tiab]', order: 20 }], origin: 'seed', added: '2026-01-01', history: [] },
      { id: 'b', label: 'B', status: 'active', promptLine: 'B line', searches: [{ label: 'b1', term: 'b1[tiab]', order: 10 }], calibration: ['b cal'], origin: 'seed', added: '2026-01-01', history: [] },
      { id: 'c', label: 'C', status: 'active', promptLine: 'C line', searches: [], origin: 'seed', added: '2026-01-01', history: [] },
    ],
  };
  topics.validate(doc);
  const prompt = topics.buildScoringPrompt(doc);
  assert.ok(prompt.indexOf('- A line') < prompt.indexOf('- B line') && prompt.indexOf('- B line') < prompt.indexOf('- C line'));
  assert.ok(prompt.indexOf('- h') < prompt.indexOf('- b cal') && prompt.indexOf('- b cal') < prompt.indexOf('- t'), 'topic calibration sits between head and tail');
  assert.deepEqual(topics.buildPubmedSearches(doc).map(s => s.label), ['b1', 'a2']);
});

test('lifecycle: fading keeps searches and calibration under the fading heading; retired drops everything', () => {
  const doc = canonicalDoc();
  const rm = doc.topics.find(t => t.id === 'muscle-power');
  rm.status = 'fading';
  let prompt = topics.buildScoringPrompt(doc);
  assert.ok(prompt.includes(`\n${doc.fadingHeading}\n  - ${rm.promptLine}`));
  assert.ok(prompt.includes(rm.calibration[0]));
  assert.ok(topics.buildPubmedSearches(doc).some(s => s.label === 'Muscle power in older adults'));
  assert.ok(prompt.indexOf(doc.fadingHeading) > prompt.indexOf('FOCUS AREAS:') && prompt.indexOf(doc.fadingHeading) < prompt.indexOf('SCORING DIMENSIONS'));

  rm.status = 'retired';
  prompt = topics.buildScoringPrompt(doc);
  assert.ok(!prompt.includes('Muscle power and rate of force development'));
  assert.ok(!prompt.includes(doc.fadingHeading));
  assert.ok(!topics.buildPubmedSearches(doc).some(s => s.label === 'Muscle power in older adults'));
  assert.equal(topics.buildPubmedSearches(doc).length, 12);
});

// ── Fail-closed loader ───────────────────────────────────────────────────────

function expectLoadFailure(t, mutate, pattern) {
  const dir = tmpdir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const doc = canonicalDoc();
  const value = mutate(doc);
  const file = writeDoc(dir, value === undefined ? doc : value);
  const runDir = path.join(dir, 'run');
  assert.throws(() => topics.loadForRun({ configPath: file, runDir }), pattern);
  assert.throws(() => topics.loadCanonical(file), pattern);
  assert.equal(fs.existsSync(path.join(runDir, 'topics.json')), false, 'no snapshot written on failure');
}

test('loader: missing file throws', (t) => {
  const dir = tmpdir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const runDir = path.join(dir, 'run');
  assert.throws(() => topics.loadForRun({ configPath: path.join(dir, 'nope.json'), runDir }), /cannot read/);
  assert.equal(fs.existsSync(runDir), false);
});

test('loader: malformed JSON throws', (t) => {
  expectLoadFailure(t, () => '{ "version": 1, ', /not valid JSON/);
});

test('loader: invalid status throws', (t) => {
  expectLoadFailure(t, doc => { doc.topics[0].status = 'paused'; }, /status must be one of/);
});

test('loader: wrong version throws', (t) => {
  expectLoadFailure(t, doc => { doc.version = 2; }, /version must be 1/);
});

test('loader: duplicate id throws', (t) => {
  expectLoadFailure(t, doc => { doc.topics[1].id = doc.topics[0].id; }, /duplicate topic id/);
});

test('loader: bad id characters throw', (t) => {
  expectLoadFailure(t, doc => { doc.topics[1].id = 'Has Spaces'; }, /id must match/);
});

test('loader: duplicate search label throws', (t) => {
  expectLoadFailure(t, doc => { doc.topics[2].searches[0].label = doc.topics[0].searches[0].label; }, /duplicate search label/);
});

test('loader: duplicate search order throws', (t) => {
  expectLoadFailure(t, doc => { doc.topics[2].searches[0].order = doc.topics[0].searches[0].order; }, /duplicate search order/);
});

test('loader: empty strings throw', (t) => {
  expectLoadFailure(t, doc => { doc.topics[0].searches[0].term = '   '; }, /term must be a non-empty string/);
});

test('loader: active topic with searches and no prompt line throws unless allowNoPromptLine', (t) => {
  expectLoadFailure(t, doc => { delete doc.topics[0].promptLine; }, /has searches but no promptLine/);
  const doc = canonicalDoc();
  delete doc.topics[0].promptLine;
  doc.topics[0].allowNoPromptLine = true;
  assert.doesNotThrow(() => topics.validate(doc));
  // A topic with a prompt line and no searches, or searches with no prompt line
  // while fading, is allowed (the Phase 2 validator warns about it).
  const doc2 = canonicalDoc();
  doc2.topics[0].status = 'fading';
  delete doc2.topics[0].promptLine;
  assert.doesNotThrow(() => topics.validate(doc2));
});

test('loader: a render failure is a load failure', () => {
  const doc = canonicalDoc();
  doc.calibrationHead = null;
  assert.throws(() => topics.validate(doc), /calibrationHead must be an array/);
  assert.throws(() => topics.buildScoringPrompt({ ...canonicalDoc(), calibrationHead: null }), /cannot render prompt/);
  assert.throws(() => topics.buildPubmedSearches({}), /cannot render searches/);
});

// ── Content hash ─────────────────────────────────────────────────────────────

test('contentHash ignores history and key order; topicHash projects one topic', () => {
  const a = canonicalDoc();
  const b = canonicalDoc();
  b.topics[0].history.push({ date: '2026-10-30', change: 'noise', by: 'test', opId: 'x', before: 'aaa', after: 'bbb' });
  assert.equal(topics.contentHash(a), topics.contentHash(b));
  const reordered = Object.fromEntries(Object.entries(a).reverse());
  assert.equal(topics.contentHash(a), topics.contentHash(reordered));
  b.topics[0].label = 'changed';
  assert.notEqual(topics.contentHash(a), topics.contentHash(b));
  assert.notEqual(topics.topicHash(a.topics[0]), topics.topicHash(b.topics[0]));
  assert.equal(topics.topicHash(a.topics[1]), topics.topicHash(b.topics[1]));
  assert.match(topics.contentHash(a), /^[0-9a-f]{64}$/);
});

test('metadata-only changes leave both versions untouched; a search change moves only discovery', () => {
  const doc = canonicalDoc();
  const sweeps = require('./poll-journals').JOURNAL_SWEEPS;
  const sp = require('./score-papers');
  const base = {
    scoring: topics.scoringVersion(topics.buildScoringPrompt(doc), sp.CONFIG),
    discovery: topics.discoveryVersion(topics.buildPubmedSearches(doc), sweeps),
  };
  doc.topics[0].label = 'renamed';
  doc.topics[0].origin = 'manual';
  assert.equal(topics.scoringVersion(topics.buildScoringPrompt(doc), sp.CONFIG), base.scoring);
  assert.equal(topics.discoveryVersion(topics.buildPubmedSearches(doc), sweeps), base.discovery);
  doc.topics[0].searches[0].term = 'sarcopenia[tiab] OR "muscle wasting"[tiab]';
  assert.equal(topics.scoringVersion(topics.buildScoringPrompt(doc), sp.CONFIG), base.scoring);
  assert.notEqual(topics.discoveryVersion(topics.buildPubmedSearches(doc), sweeps), base.discovery);
});

// ── One configuration per run ────────────────────────────────────────────────

test('loadForRun snapshots on first use and later consumers read the snapshot even if the config changes', (t) => {
  const dir = tmpdir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const doc = canonicalDoc();
  const configPath = writeDoc(dir, doc, 'config.json');
  const runDir = path.join(dir, 'run');

  const first = topics.loadForRun({ configPath, runDir });
  assert.equal(first.__source, path.join(runDir, 'topics.json'));
  assert.ok(fs.existsSync(path.join(runDir, 'topics.json')));
  const pollPrompt = topics.buildScoringPrompt(first);

  // The config changes between the poll and the score step (a hand edit or an apply).
  doc.topics = doc.topics.filter(x => x.id !== 'muscle-power');
  writeDoc(dir, doc, 'config.json');

  const second = topics.loadForRun({ configPath, runDir });
  assert.equal(topics.buildScoringPrompt(second), pollPrompt, 'score step uses the snapshot, not the changed file');
  assert.ok(topics.buildScoringPrompt(second).includes('Muscle power and rate of force development'));
  // The writer entry point sees the latest canonical file and never touches the snapshot.
  const canonical = topics.loadCanonical(configPath);
  assert.ok(!topics.buildScoringPrompt(canonical).includes('Muscle power and rate of force development'));
  assert.equal(topics.buildScoringPrompt(topics.loadForRun({ configPath, runDir })), pollPrompt);
});

test('loadForRun without a run dir validates the config and writes nothing', (t) => {
  const dir = tmpdir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const configPath = writeDoc(dir, canonicalDoc(), 'config.json');
  const doc = topics.loadForRun({ configPath, runDir: null });
  assert.equal(doc.__source, configPath);
  assert.deepEqual(fs.readdirSync(dir), ['config.json']);
});
