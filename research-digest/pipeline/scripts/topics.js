/**
 * topics.js: the research interests as data ("Living Interests").
 *
 * config/topics.json holds the FOCUS AREAS bullets of the scoring prompt, the
 * PubMed keyword searches and the topic-specific calibration examples. This
 * module is the only reader and the only renderer of that file:
 *
 *   loadCanonical(path)       writer entry point (topic-apply.js). Validates and
 *                             returns the file at `path`. Never touches a run
 *                             snapshot, so apply always sees the latest file.
 *   loadForRun(opts)          consumer entry point (poll-journals, score-papers,
 *                             digest-stats). Returns $DIGEST_RUN_DIR/topics.json
 *                             if it exists; otherwise validates config/topics.json,
 *                             copies it into the run dir when DIGEST_RUN_DIR is
 *                             set, and returns it. One configuration per run.
 *   buildScoringPrompt(doc)   the exact SCORING_PROMPT text.
 *   buildPubmedSearches(doc)  [{label, term}] in search `order`.
 *   contentHash(doc)          sha256 of the canonical JSON with every topic's
 *                             `history` removed (so recording a history entry
 *                             does not change the value).
 *   topicHash(topic)          same projection for one topic object.
 *   scoringVersion(), discoveryVersion()  run-level audit hashes.
 *
 * Fails closed: every validation or render failure throws before anything is
 * returned. poll-journals.js requires this module at top level, outside its
 * optional-scoring try/catch, so a bad file aborts the process before any
 * PubMed fetch, seen-set change or Supabase write.
 *
 * Paths: DIGEST_TOPICS_FILE overrides config/topics.json. If neither exists,
 * loadForRun() falls back to config/topics.example.json with a warning, so a
 * fresh clone can dry-run; poll-journals.js refuses --commit on the example.
 * loadCanonical() never falls back: the writer only edits a real file.
 */

'use strict';

const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

const PIPELINE_DIR = path.resolve(__dirname, '..');
const DEFAULT_CONFIG_PATH = path.join(PIPELINE_DIR, 'config', 'topics.json');
const CONFIG_PATH = process.env.DIGEST_TOPICS_FILE ? path.resolve(process.env.DIGEST_TOPICS_FILE) : DEFAULT_CONFIG_PATH;
const EXAMPLE_PATH = path.join(PIPELINE_DIR, 'config', 'topics.example.json');
const LOCK_PATH = CONFIG_PATH === DEFAULT_CONFIG_PATH ? path.join(PIPELINE_DIR, 'config', 'topics.lock') : `${CONFIG_PATH}.lock`;
const SNAPSHOT_NAME = 'topics.json';

const STATUSES = ['active', 'fading', 'retired'];
const ORIGINS = ['seed', 'manual', 'new-topic-skill', 'suggestion'];

// ── Prompt skeleton (not researcher-specific; the data file supplies the rest) ──

const PROMPT_INTRO = 'You are scoring scientific paper abstracts for relevance to a specific researcher.';

const PROMPT_DIMENSIONS = [
  'SCORING DIMENSIONS (use decimals like 7.5, 6.0):',
  "1. RELEVANCE (1-10): How directly useful is this paper to the researcher's program?",
  '2. SURPRISE (1-10): How unexpected relative to their usual reading? High surprise = novel angle, adjacent field, unexpected connection they would not have found themselves.',
  '',
  'IMPORTANT: Use the FULL range. Scores of 9-10 should be RARE (0-1 per batch maximum). Most papers land 3-7.',
  '',
  'CALIBRATION:',
];

const PROMPT_OUTPUT = [
  '',
  'OUTPUT: Return ONLY a valid JSON array. One object per paper, in same order as input:',
  '[{"id":"paper_id","relevance":7.5,"surprise":5.0,"reason":"One sentence why this is or isn\'t relevant."},...]',
];

// ── Validation ────────────────────────────────────────────────────────────────

class TopicsError extends Error {
  constructor(msg) { super(`topics.json: ${msg}`); this.name = 'TopicsError'; }
}

const fail = msg => { throw new TopicsError(msg); };
const isNonEmptyString = v => typeof v === 'string' && v.trim().length > 0;
const isDate = v => typeof v === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(v);

function assertStringArray(arr, where, allowEmpty = false) {
  if (!Array.isArray(arr)) fail(`${where} must be an array`);
  if (!allowEmpty && arr.length === 0) fail(`${where} must not be empty`);
  arr.forEach((s, i) => { if (!isNonEmptyString(s)) fail(`${where}[${i}] must be a non-empty string`); });
}

function validate(doc) {
  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) fail('top level must be an object');
  if (doc.version !== 1) fail(`version must be 1 (got ${JSON.stringify(doc.version)})`);
  if (!isNonEmptyString(doc.researcherHeader)) fail('researcherHeader must be a non-empty string');
  if (!isNonEmptyString(doc.fadingHeading)) fail('fadingHeading must be a non-empty string');
  assertStringArray(doc.calibrationHead, 'calibrationHead', true);
  assertStringArray(doc.calibrationTail, 'calibrationTail', true);
  if (!Array.isArray(doc.topics)) fail('topics must be an array');

  const ids = new Set();
  const labels = new Set();
  const orders = new Set();
  doc.topics.forEach((t, i) => {
    const where = `topics[${i}]`;
    if (!t || typeof t !== 'object' || Array.isArray(t)) fail(`${where} must be an object`);
    if (!isNonEmptyString(t.id) || !/^[a-z0-9-]+$/.test(t.id)) fail(`${where}.id must match [a-z0-9-]+ (got ${JSON.stringify(t.id)})`);
    if (ids.has(t.id)) fail(`duplicate topic id "${t.id}"`);
    ids.add(t.id);
    if (!isNonEmptyString(t.label)) fail(`${t.id}: label must be a non-empty string`);
    if (!STATUSES.includes(t.status)) fail(`${t.id}: status must be one of ${STATUSES.join(', ')} (got ${JSON.stringify(t.status)})`);
    if (t.promptLine !== undefined && !isNonEmptyString(t.promptLine)) fail(`${t.id}: promptLine must be a non-empty string when present`);
    if (!Array.isArray(t.searches)) fail(`${t.id}: searches must be an array (may be empty)`);
    t.searches.forEach((s, j) => {
      const sw = `${t.id}.searches[${j}]`;
      if (!s || typeof s !== 'object') fail(`${sw} must be an object`);
      if (!isNonEmptyString(s.label)) fail(`${sw}.label must be a non-empty string`);
      if (!isNonEmptyString(s.term)) fail(`${sw}.term must be a non-empty string`);
      if (!Number.isInteger(s.order)) fail(`${sw}.order must be an integer`);
      if (labels.has(s.label)) fail(`duplicate search label "${s.label}"`);
      if (orders.has(s.order)) fail(`duplicate search order ${s.order} ("${s.label}")`);
      labels.add(s.label);
      orders.add(s.order);
    });
    if (t.calibration !== undefined) assertStringArray(t.calibration, `${t.id}.calibration`, true);
    if (!ORIGINS.includes(t.origin)) fail(`${t.id}: origin must be one of ${ORIGINS.join(', ')}`);
    if (!isDate(t.added)) fail(`${t.id}: added must be YYYY-MM-DD`);
    if (!Array.isArray(t.history)) fail(`${t.id}: history must be an array`);
    t.history.forEach((h, k) => {
      if (!h || typeof h !== 'object') fail(`${t.id}.history[${k}] must be an object`);
      if (!isDate(h.date)) fail(`${t.id}.history[${k}].date must be YYYY-MM-DD`);
      if (!isNonEmptyString(h.change)) fail(`${t.id}.history[${k}].change must be a non-empty string`);
      if (!isNonEmptyString(h.by)) fail(`${t.id}.history[${k}].by must be a non-empty string`);
    });
    if (t.allowNoPromptLine !== undefined && typeof t.allowNoPromptLine !== 'boolean') fail(`${t.id}: allowNoPromptLine must be boolean`);
    // Seen-set trap: a running search whose papers no prompt line describes
    // scores them low, and they are marked seen forever.
    if (t.status === 'active' && t.searches.length > 0 && !t.promptLine && t.allowNoPromptLine !== true) {
      fail(`${t.id}: active topic has searches but no promptLine (set allowNoPromptLine: true to override)`);
    }
  });

  // Render both outputs now so a render failure is a load failure.
  buildScoringPrompt(doc);
  buildPubmedSearches(doc);
  return doc;
}

// ── Renderers ─────────────────────────────────────────────────────────────────

function buildScoringPrompt(doc) {
  if (!doc || !Array.isArray(doc.topics)) throw new TopicsError('cannot render prompt: topics missing');
  if (!isNonEmptyString(doc.researcherHeader)) throw new TopicsError('cannot render prompt: researcherHeader missing');
  if (!Array.isArray(doc.calibrationHead) || !Array.isArray(doc.calibrationTail)) throw new TopicsError('cannot render prompt: calibration lists missing');

  const active = doc.topics.filter(t => t.status === 'active' && t.promptLine);
  const fading = doc.topics.filter(t => t.status === 'fading' && t.promptLine);
  const withCalibration = doc.topics.filter(t => t.status !== 'retired' && Array.isArray(t.calibration) && t.calibration.length);

  const lines = [PROMPT_INTRO, '', doc.researcherHeader, 'FOCUS AREAS:'];
  for (const t of active) lines.push(`- ${t.promptLine}`);
  if (fading.length) {
    if (!isNonEmptyString(doc.fadingHeading)) throw new TopicsError('cannot render prompt: fadingHeading missing');
    lines.push(doc.fadingHeading);
    for (const t of fading) lines.push(`  - ${t.promptLine}`);
  }
  lines.push('', ...PROMPT_DIMENSIONS);
  for (const c of doc.calibrationHead) lines.push(`- ${c}`);
  for (const t of withCalibration) for (const c of t.calibration) lines.push(`- ${c}`);
  for (const c of doc.calibrationTail) lines.push(`- ${c}`);
  lines.push(...PROMPT_OUTPUT);
  return lines.join('\n');
}

// Active and fading searches, sorted by `order`; objects are exactly
// {label, term} in that key order so JSON.stringify matches the old literal.
function buildPubmedSearches(doc) {
  if (!doc || !Array.isArray(doc.topics)) throw new TopicsError('cannot render searches: topics missing');
  const out = [];
  for (const t of doc.topics) {
    if (t.status === 'retired') continue;
    for (const s of t.searches || []) out.push({ order: s.order, label: s.label, term: s.term, topicId: t.id });
  }
  out.sort((a, b) => a.order - b.order);
  return out.map(s => ({ label: s.label, term: s.term }));
}

// Same as buildPubmedSearches but keeps the owning topic id (for --only and
// the drift detector's coverage check).
function searchesWithTopic(doc) {
  const out = [];
  for (const t of doc.topics) {
    if (t.status === 'retired') continue;
    for (const s of t.searches || []) out.push({ order: s.order, label: s.label, term: s.term, topicId: t.id, status: t.status });
  }
  return out.sort((a, b) => a.order - b.order);
}

// ── Hashes ────────────────────────────────────────────────────────────────────

function canonicalJSON(v) {
  if (v === undefined) return undefined;
  if (Array.isArray(v)) return '[' + v.map(x => canonicalJSON(x) ?? 'null').join(',') + ']';
  if (v && typeof v === 'object') {
    const parts = [];
    for (const k of Object.keys(v).sort()) {
      const c = canonicalJSON(v[k]);
      if (c !== undefined) parts.push(JSON.stringify(k) + ':' + c);
    }
    return '{' + parts.join(',') + '}';
  }
  return JSON.stringify(v);
}

const sha256 = s => crypto.createHash('sha256').update(s).digest('hex');

function stripHistory(topic) {
  const { history, ...rest } = topic; // eslint-disable-line no-unused-vars
  return rest;
}

function contentHash(doc) {
  const projected = { ...doc, topics: (doc.topics || []).map(stripHistory) };
  return sha256(canonicalJSON(projected));
}

function topicHash(topic) {
  return sha256(canonicalJSON(stripHistory(topic)));
}

// sha256(SCORING_PROMPT + JSON(CONFIG)): what digest-stats.js has always
// computed. Arguments default to the live score-papers values (lazy require,
// because score-papers requires this module).
function scoringVersion(prompt, config) {
  if (prompt === undefined || config === undefined) {
    const sp = require('./score-papers');
    prompt = prompt === undefined ? sp.SCORING_PROMPT : prompt;
    config = config === undefined ? sp.CONFIG : config;
  }
  return sha256(prompt + JSON.stringify(config));
}

// sha256(JSON(PUBMED_SEARCHES) + JSON(JOURNAL_SWEEPS)). Defaults to the live
// poll-journals values.
function discoveryVersion(searches, sweeps) {
  if (searches === undefined || sweeps === undefined) {
    const pj = require('./poll-journals');
    searches = searches === undefined ? pj.PUBMED_SEARCHES : searches;
    sweeps = sweeps === undefined ? pj.JOURNAL_SWEEPS : sweeps;
  }
  return sha256(JSON.stringify(searches) + JSON.stringify(sweeps));
}

// ── Loaders ───────────────────────────────────────────────────────────────────

function readDoc(file) {
  let raw;
  try {
    raw = fs.readFileSync(file, 'utf8');
  } catch (e) {
    throw new TopicsError(`cannot read ${file}: ${e.message}`);
  }
  let doc;
  try {
    doc = JSON.parse(raw);
  } catch (e) {
    throw new TopicsError(`${file} is not valid JSON: ${e.message}`);
  }
  return validate(doc);
}

// Writer entry point. Explicit path wins; never reads or writes a snapshot,
// never falls back to the example file.
function loadCanonical(file = CONFIG_PATH) {
  if (file === CONFIG_PATH && !fs.existsSync(file) && fs.existsSync(EXAMPLE_PATH)) {
    throw new TopicsError(`cannot read ${file}: it does not exist. Copy config/topics.example.json to config/topics.json and edit it for your field.`);
  }
  return readDoc(file);
}

// The file a consumer reads when no explicit path is given: the configured
// topics file, or the shipped example (with a warning) on a fresh clone.
function defaultConsumerPath() {
  if (fs.existsSync(CONFIG_PATH) || !fs.existsSync(EXAMPLE_PATH)) return CONFIG_PATH;
  if (!defaultConsumerPath.warned) {
    console.warn(`WARNING: ${CONFIG_PATH} not found; using ${EXAMPLE_PATH}. Copy it to config/topics.json and edit it before relying on results.`);
    defaultConsumerPath.warned = true;
  }
  return EXAMPLE_PATH;
}

// True when a loaded document came from the shipped example file.
function isExample(doc) {
  return Boolean(doc && doc.__fromExample);
}

// Consumer entry point. opts: { configPath, runDir } for tests; defaults are
// config/topics.json and $DIGEST_RUN_DIR. Returns { ...doc } and sets
// doc.__source to the file actually read (non-enumerable, not hashed).
function loadForRun(opts = {}) {
  const configPath = opts.configPath || defaultConsumerPath();
  const fromExample = configPath === EXAMPLE_PATH;
  const runDir = opts.runDir !== undefined ? opts.runDir : (process.env.DIGEST_RUN_DIR || null);
  const snapshot = runDir ? path.join(runDir, SNAPSHOT_NAME) : null;

  if (snapshot && fs.existsSync(snapshot)) {
    const doc = readDoc(snapshot);
    Object.defineProperty(doc, '__source', { value: snapshot, enumerable: false });
    return doc;
  }
  const doc = readDoc(configPath);
  if (fromExample) Object.defineProperty(doc, '__fromExample', { value: true, enumerable: false });
  if (snapshot) {
    if (!fs.existsSync(runDir)) fs.mkdirSync(runDir, { recursive: true });
    // Copy the validated bytes, atomically, so a concurrent reader never sees a partial file.
    const tmp = `${snapshot}.tmp.${process.pid}`;
    fs.writeFileSync(tmp, fs.readFileSync(configPath));
    fs.renameSync(tmp, snapshot);
    Object.defineProperty(doc, '__source', { value: snapshot, enumerable: false });
  } else {
    Object.defineProperty(doc, '__source', { value: configPath, enumerable: false });
  }
  return doc;
}

module.exports = {
  CONFIG_PATH,
  EXAMPLE_PATH,
  isExample,
  LOCK_PATH,
  SNAPSHOT_NAME,
  STATUSES,
  ORIGINS,
  TopicsError,
  validate,
  loadCanonical,
  loadForRun,
  buildScoringPrompt,
  buildPubmedSearches,
  searchesWithTopic,
  canonicalJSON,
  contentHash,
  topicHash,
  scoringVersion,
  discoveryVersion,
};
