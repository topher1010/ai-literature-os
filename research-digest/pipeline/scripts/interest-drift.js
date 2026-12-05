#!/usr/bin/env node
/**
 * interest-drift.js: monthly interest-drift detector ("Living Interests").
 *
 * Notices when you keep adding papers to your vault that no digest search
 * covers (new-topic trigger) and when an active topic puts papers on the page
 * that you review but never save or add (fading trigger). Writes suggestion
 * rows to Supabase `topic_suggestions`; the digest page asks with one card
 * (frontend lib/topic-card.js). Nothing else: no vault writes, no topics.json
 * writes. An accepted card is applied by the next weekly run's Step 0
 * (topic-apply.js --from-supabase).
 *
 * Schedule: cron every Sunday, after the weekly run (see pipeline/README.md).
 * The script takes an exclusive flock on data/drift.lock and runs only when
 * data/drift-runs.json has no `completed` entry for this calendar month AND
 * today's weekly run has finished (a score-with-claude papers event with a
 * terminal result, or poll-journals `no-new-papers`). A month whose first
 * Sunday was ineligible is caught up the next Sunday. A `started` entry older
 * than 6 hours is abandoned and retried.
 *
 * Staged pattern: this script stages inputs deterministically, the LLM reasons
 * over the staged text with zero tools (claude-p-args.js), and this script
 * validates the JSON and writes rows. The model never fetches or writes.
 *
 * Inputs (deterministic):
 *   cohort(windowDays)   vault papers with an `added` date in the window from
 *                        the date-added sidecar (DIGEST_ADDED_DATES, default
 *                        $NAV_DIR/_added-dates.json; format below), via
 *                        manual|unknown, minus digest saves (PMID or DOI match
 *                        against Supabase `papers`). PMID-bearing papers can
 *                        trigger; DOI-only are listed as "not assessed".
 *   coverage             for each PMID-bearing cohort paper: does any active or
 *                        fading topic search, any journal sweep, or any declined /
 *                        pending draft search match it (pmid[uid], no date window)?
 *                        esearch error or truncation -> unknown (cannot trigger).
 *   clusters             $NAV_DIR/_topic-*.md membership (not _topic-bridges.md),
 *                        as written by vault-pipeline/scripts/cluster-vault-graph.py.
 *   decisions            every topic_suggestions row in this job's environment.
 *
 * Date-added sidecar format: a JSON object keyed by PMID (or "doi:<doi>" for a
 * paper without one): { "<key>": { "pmid", "doi", "file", "added": "YYYY-MM-DD",
 * "via": "manual" | "digest-save" | "unknown", "basis" } }. Your intake script
 * writes an entry when it adds a paper; `via: digest-save` marks papers that
 * came from the digest's Save button, which never count as drift.
 * DIGEST_ADDED_DATES_REPAIR_CMD (optional) is run first with `--json` (and
 * `--dry-run` on a dry run) to fill gaps; it must print JSON on stdout.
 *
 * Environment selector: TOPIC_SUGGESTIONS_ENV (default production) scopes every
 * query, op_id and insert. Caps: 2 add rows and 1 fade row per calendar month,
 * counted across re-runs. LLM budget: 1 grouping call + at most 3 drafts checked
 * (1 drafting + 4 scoring calls each) = 16 calls per month. Failures raise the
 * alert `Research digest - interest drift failed (<month>)` through notify.js.
 *
 * Usage:
 *   node interest-drift.js                 # the Sunday job (needs the lock)
 *   node interest-drift.js --dry-run       # writes nothing anywhere; prints what it would do
 *   node interest-drift.js --dry-run --no-llm   # stop before any LLM call
 *   node interest-drift.js --force         # ignore the month check only
 *   node interest-drift.js --json          # machine-readable report
 */

'use strict';

const crypto = require('crypto');
const fs = require('fs');
const https = require('https');
const path = require('path');
const { execFileSync, spawnSync } = require('child_process');

const topicsMod = require('./topics');
const { CLAUDE_P_ZERO_TOOL_FLAGS, wrapUntrusted } = require('./claude-p-args');
const topicCheck = require('./topic-check');
const { JOURNAL_SWEEPS } = require('./poll-journals');
const { parsePubMedXML } = require('./poll-journals');
const { normalizeDoi } = require('./digest-stats');
const { notify } = require('./notify');

const PIPELINE_DIR = path.resolve(__dirname, '..');
// NAV_DIR follows the vault pipeline's convention (default $VAULT_DIR/../nav).
const NAV_DIR = process.env.NAV_DIR
  ? path.resolve(process.env.NAV_DIR)
  : (process.env.VAULT_DIR ? path.join(path.resolve(process.env.VAULT_DIR), '..', 'nav') : null);
const PATHS = {
  runs: path.join(PIPELINE_DIR, 'runs'),
  driftRuns: path.join(PIPELINE_DIR, 'data', 'drift-runs.json'),
  driftLock: path.join(PIPELINE_DIR, 'data', 'drift.lock'),
  driftWork: path.join(PIPELINE_DIR, 'data', 'drift-work'),
  checks: path.join(PIPELINE_DIR, 'data', 'topic-checks'),
  sidecar: process.env.DIGEST_ADDED_DATES
    ? path.resolve(process.env.DIGEST_ADDED_DATES)
    : (NAV_DIR ? path.join(NAV_DIR, '_added-dates.json') : null),
  clusters: NAV_DIR,
  repairCmd: process.env.DIGEST_ADDED_DATES_REPAIR_CMD || null,
};

const RULES = {
  detectionWindowDays: 90,
  triggerCount: 3,
  overlapSuppress: 2,
  maxAddsPerMonth: 2,
  maxFadesPerMonth: 1,
  maxDraftsChecked: 3,
  llmBudget: 16,
  checkBudgetPerDraft: 4,          // scoring calls inside topic-check; the draft call is separate
  fadeWindowDays: 180,
  fadeMinExposures: 10,
  displayCutoff: 4.5,
  pendingExpiryDays: 60,
  abandonedAfterMs: 6 * 3600 * 1000,
  uidChunk: 200,
};

const TERMINAL_SCORE_RESULTS = new Set(['success', 'partial', 'abort', 'nothing-to-score', 'supabase-unconfigured']);
const SUPPRESSING_ADD_STATUSES = new Set(['pending', 'accepted', 'snoozed', 'never', 'applied']);
const DRAFT_COVERAGE_STATUSES = new Set(['never', 'pending', 'accepted', 'snoozed']);
const FADE_SUPPRESS_STATUSES = new Set(['pending', 'accepted', 'snoozed', 'never']);

const sha256 = s => crypto.createHash('sha256').update(s).digest('hex');
const isoDate = d => new Date(d).toISOString().slice(0, 10);
const daysBetween = (a, b) => Math.floor((new Date(b) - new Date(a)) / 864e5);
const pause = ms => new Promise(r => setTimeout(r, ms));

function monthOf(now) {
  const d = new Date(now);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
}
function localYmd(now) {
  const d = new Date(now);
  return `${d.getFullYear()}${String(d.getMonth() + 1).padStart(2, '0')}${String(d.getDate()).padStart(2, '0')}`;
}
function slugify(s) {
  return String(s || 'theme').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 50) || 'theme';
}

// ── Eligibility (pure) ───────────────────────────────────────────────────────

// runsState: { months: { 'YYYY-MM': { status, startedAt, ... } } }
// todayReport: parsed run-report.json of today's newest weekly run, or null.
function weeklyRunFinished(report) {
  if (!report || !Array.isArray(report.events)) return false;
  return report.events.some(e =>
    (e.stage === 'score-with-claude' && e.kind === 'papers' && TERMINAL_SCORE_RESULTS.has(e.result)) ||
    (e.stage === 'poll-journals' && e.result === 'no-new-papers'));
}

function decideEligibility({ runsState, todayReport, now, force = false }) {
  const month = monthOf(now);
  const entry = (runsState.months || {})[month];
  if (entry && entry.status === 'completed' && !force) return { eligible: false, reason: 'month-completed', month };
  if (entry && entry.status === 'started') {
    const age = new Date(now) - new Date(entry.startedAt);
    if (age < RULES.abandonedAfterMs) return { eligible: false, reason: 'in-progress', month };
  }
  if (!weeklyRunFinished(todayReport)) return { eligible: false, reason: 'weekly-not-finished', month };
  return { eligible: true, reason: entry && entry.status === 'started' ? 'retry-abandoned' : entry && entry.status === 'failed' ? 'retry-failed' : 'first-eligible-sunday', month };
}

// Today's newest weekly run dir (no suffix such as -backfill), or null.
function findTodayReport(runsDir, now) {
  if (!fs.existsSync(runsDir)) return null;
  const prefix = localYmd(now);
  const dirs = fs.readdirSync(runsDir).filter(d => /^\d{8}T\d{6}$/.test(d) && d.startsWith(prefix)).sort().reverse();
  for (const d of dirs) {
    const f = path.join(runsDir, d, 'run-report.json');
    if (!fs.existsSync(f)) continue;
    try { return { dir: d, report: JSON.parse(fs.readFileSync(f, 'utf8')) }; } catch { /* next */ }
  }
  return null;
}

// ── Cohort (pure) ────────────────────────────────────────────────────────────

// sidecar: { key: {pmid, doi, file, added, via, basis} }. saved: { pmids: Set, dois: Set }.
function cohort(sidecar, windowDays, now, saved = { pmids: new Set(), dois: new Set() }) {
  const since = new Date(now); since.setDate(since.getDate() - windowDays);
  const sinceIso = isoDate(since);
  const pmidBearing = [], doiOnly = [], digestSaves = [];
  for (const [key, e] of Object.entries(sidecar)) {
    if (!e || !e.added || e.added < sinceIso || e.added > isoDate(now)) continue;
    if (!(e.via === 'manual' || e.via === 'unknown')) continue;
    const pmid = e.pmid ? String(e.pmid) : null;
    const doi = normalizeDoi(e.doi);
    const isSave = (pmid && saved.pmids.has(pmid)) || (doi && saved.dois.has(doi));
    const item = { key, pmid, doi, file: e.file, added: e.added, via: e.via, basis: e.basis };
    if (isSave) digestSaves.push(item);
    else if (pmid) pmidBearing.push(item);
    else doiOnly.push(item);
  }
  return { windowDays, since: sinceIso, pmidBearing, doiOnly, digestSaves };
}

function savedIdentity(savedRows) {
  const pmids = new Set(), dois = new Set();
  for (const r of savedRows) {
    if (r.pmid) pmids.add(String(r.pmid));
    const d = normalizeDoi(r.doi) || normalizeDoi(r.paper_id);
    if (d) dois.add(d);
  }
  return { pmids, dois };
}

// ── Coverage (IO through esearchUids) ────────────────────────────────────────

// The full coverage search set: active + fading topic searches, journal sweeps,
// and the draft searches of declined or pending add rows.
function coverageSearches(doc, sweeps, suggestionRows, now) {
  const out = [];
  for (const s of topicsMod.searchesWithTopic(doc)) out.push({ label: `PubMed: ${s.label}`, term: s.term, kind: 'topic', topicId: s.topicId });
  for (const j of sweeps) out.push({ label: `Journal: ${j.label}`, term: j.journal, kind: 'sweep' });
  for (const r of suggestionRows) {
    if (r.kind !== 'add' || !DRAFT_COVERAGE_STATUSES.has(r.status)) continue;
    if (r.status === 'snoozed' && r.snooze_until && new Date(r.snooze_until) <= new Date(now)) continue;
    for (const s of (r.draft && r.draft.searches) || []) out.push({ label: `Draft (${r.status}): ${s.label}`, term: s.term, kind: 'draft', rowId: r.id });
  }
  return out;
}

// Returns Map pmid -> { status: 'covered'|'uncovered'|'unknown', matches: [labels] }.
async function classifyCoverage(pmids, searches, esearchUids, log = () => {}) {
  const result = new Map(pmids.map(p => [p, { status: 'uncovered', matches: [] }]));
  for (let i = 0; i < pmids.length; i += RULES.uidChunk) {
    const chunk = pmids.slice(i, i + RULES.uidChunk);
    let chunkUnknown = false;
    for (const s of searches) {
      try {
        const hits = await esearchUids(s.term, chunk);
        for (const id of hits) if (result.has(id)) result.get(id).matches.push(s.label);
      } catch (e) {
        chunkUnknown = true;
        log(`  coverage: ${s.label}: ${e.message}`);
      }
    }
    for (const id of chunk) {
      const r = result.get(id);
      if (r.matches.length) r.status = 'covered';
      else if (chunkUnknown) r.status = 'unknown';
    }
  }
  return result;
}

// ── Clusters (pure) ──────────────────────────────────────────────────────────

function parseClusters(dir) {
  const clusters = new Map();   // name -> Set(pmid)
  if (!fs.existsSync(dir)) return clusters;
  for (const f of fs.readdirSync(dir)) {
    if (!/^_topic-.*\.md$/.test(f) || f === '_topic-bridges.md') continue;
    const text = fs.readFileSync(path.join(dir, f), 'utf8');
    const nameMatch = text.match(/^# Topic: (.+)$/m);
    if (!nameMatch) continue;
    const pmids = new Set([...text.matchAll(/PMID (\d+)/g)].map(m => m[1]));
    clusters.set(nameMatch[1].trim(), { file: f, pmids });
  }
  return clusters;
}

// Groups uncovered PMIDs by cluster, largest first, each paper counted once.
// Returns { candidates: [{ theme, source: 'cluster', pmids }], unclustered: [pmids] }.
function groupByClusters(uncovered, clusters) {
  const remaining = new Set(uncovered);
  const ranked = [...clusters.entries()]
    .map(([name, c]) => ({ name, file: c.file, members: uncovered.filter(p => c.pmids.has(p)) }))
    .filter(c => c.members.length >= RULES.triggerCount)
    .sort((a, b) => b.members.length - a.members.length || a.name.localeCompare(b.name));
  const candidates = [];
  for (const c of ranked) {
    const members = c.members.filter(p => remaining.has(p));
    if (members.length < RULES.triggerCount) continue;
    for (const p of members) remaining.delete(p);
    candidates.push({ theme: c.name, source: 'cluster', file: c.file, pmids: members });
  }
  const inAnyCluster = new Set([...clusters.values()].flatMap(c => [...c.pmids]));
  const unclustered = [...remaining].filter(p => !inAnyCluster.has(p));
  const clusteredButBelow = [...remaining].filter(p => inAnyCluster.has(p));
  return { candidates, unclustered, clusteredButBelow };
}

// Second, cheaper suppression: triggering PMIDs overlap by >= 2 with a prior row.
function suppressByOverlap(candidates, rows, now) {
  const active = rows.filter(r => r.kind === 'add' && SUPPRESSING_ADD_STATUSES.has(r.status) &&
    !(r.status === 'snoozed' && r.snooze_until && new Date(r.snooze_until) <= new Date(now)));
  const kept = [], dropped = [];
  for (const c of candidates) {
    const hit = active.find(r => (r.trigger_pmids || []).filter(p => c.pmids.includes(String(p))).length >= RULES.overlapSuppress);
    if (hit) dropped.push({ ...c, suppressedBy: { id: hit.id, status: hit.status, theme_key: hit.theme_key } });
    else kept.push(c);
  }
  return { kept, dropped };
}

function monthCounts(rows, month) {
  const inMonth = rows.filter(r => r.created_at && r.created_at.slice(0, 7) === month);
  return { adds: inMonth.filter(r => r.kind === 'add').length, fades: inMonth.filter(r => r.kind === 'fade').length };
}

// ── Fading (pure decision over prepared inputs) ──────────────────────────────

function batchDate(row) {
  if (row.added_date) return String(row.added_date).slice(0, 10);
  const b = String(row.batch || '');
  const w = b.match(/^(\d{4})-W(\d{2})$/);
  if (w) {
    // Monday of ISO week 1 is the Monday on or before January 4.
    const jan4 = new Date(Date.UTC(+w[1], 0, 4));
    const week1Monday = jan4.getTime() - ((jan4.getUTCDay() + 6) % 7) * 864e5;
    return isoDate(new Date(week1Monday + (+w[2] - 1) * 7 * 864e5));
  }
  return /^\d{4}-\d{2}-\d{2}$/.test(b) ? b : null;
}

// topic: topics.json topic. rows: suggestion rows for env. exposures: PMIDs shown
// at >= 4.5 in dismissed batches within the window that the topic's searches
// match (already computed by the caller), savedAmong: how many of them were
// saved, manualMatches: cohort(window) manual adds matching the topic's searches.
function fadeWindow(topic, rows, now) {
  const keeps = rows.filter(r => r.kind === 'fade' && r.topic_id === topic.id && r.status === 'snoozed' && r.decided_at).map(r => r.decided_at.slice(0, 10));
  const floor = new Date(now); floor.setDate(floor.getDate() - RULES.fadeWindowDays);
  const start = [isoDate(floor), topic.added, ...keeps].sort().pop();
  return { start, days: daysBetween(start, now) };
}

function fadeDecision({ topic, rows, now, window, exposureCount, exposureUnknown, savedAmong, manualMatches }) {
  if (!topic.searches || !topic.searches.length) return { fade: false, reason: 'not-measurable: no searches' };
  const sup = rows.find(r => r.kind === 'fade' && r.topic_id === topic.id && FADE_SUPPRESS_STATUSES.has(r.status) &&
    !(r.status === 'snoozed' && r.snooze_until && new Date(r.snooze_until) <= new Date(now)));
  if (sup) return { fade: false, reason: `suppressed: existing fade row ${sup.status}` };
  if (window.days < RULES.fadeWindowDays) return { fade: false, reason: `not-measurable: window ${window.days} days (needs ${RULES.fadeWindowDays})` };
  if (exposureUnknown) return { fade: false, reason: 'not-measurable: esearch error while attributing exposures' };
  if (exposureCount < RULES.fadeMinExposures) return { fade: false, reason: `not-measurable: ${exposureCount} reviewed exposures (needs ${RULES.fadeMinExposures})` };
  if (savedAmong > 0) return { fade: false, reason: `active: ${savedAmong} of ${exposureCount} reviewed papers saved` };
  if (manualMatches > 0) return { fade: false, reason: `active: ${manualMatches} manual add(s) in the window match the searches` };
  return { fade: true, reason: `no saves on ${exposureCount} reviewed papers and no matching manual adds over ${window.days} days` };
}

// ── Row builders (pure) ──────────────────────────────────────────────────────

function opId(env, month, kind, key) { return `${env}:${month}:${kind}:${key}`; }

function buildAddRow({ env, month, draft, themeKey, doc, triggerPmids, evidence }) {
  const clean = { label: draft.label, promptLine: draft.promptLine, searches: draft.searches.map(s => ({ label: s.label, term: s.term })), ...(draft.calibration && draft.calibration.length ? { calibration: draft.calibration } : {}) };
  return {
    env, op_id: opId(env, month, 'add', themeKey), kind: 'add', topic_id: null, theme_key: themeKey,
    draft: clean, draft_hash: sha256(topicsMod.canonicalJSON(clean)),
    base_config_version: topicsMod.contentHash(doc), target_topic_hash: null,
    trigger_pmids: triggerPmids, evidence, status: 'pending',
  };
}

function buildFadeRow({ env, month, topic, doc, triggerPmids, evidence }) {
  return {
    env, op_id: opId(env, month, 'fade', topic.id), kind: 'fade', topic_id: topic.id, theme_key: null,
    draft: { label: topic.label, promptLine: topic.promptLine || null, searches: topic.searches.map(s => ({ label: s.label, term: s.term })) },
    draft_hash: sha256(topicsMod.canonicalJSON({ label: topic.label, promptLine: topic.promptLine || null, searches: topic.searches.map(s => ({ label: s.label, term: s.term })) })),
    base_config_version: topicsMod.contentHash(doc), target_topic_hash: topicsMod.topicHash(topic),
    trigger_pmids: triggerPmids, evidence, status: 'pending',
  };
}

// ── IO layer (replaceable in tests) ──────────────────────────────────────────

function supabaseRequest(method, urlPath, { body, prefer, range, timeoutMs = 30000 } = {}) {
  const base = process.env.SUPABASE_URL, key = process.env.SUPABASE_SERVICE_KEY;
  if (!base || !key) throw new Error('SUPABASE_URL and SUPABASE_SERVICE_KEY must be set');
  const url = new URL(urlPath, base);
  const data = body ? JSON.stringify(body) : null;
  return new Promise((resolve, reject) => {
    const headers = { apikey: key, Authorization: `Bearer ${key}`, 'Content-Type': 'application/json', 'Range-Unit': 'items' };
    if (prefer) headers.Prefer = prefer;
    if (range) headers.Range = range;   // PostgREST caps one response at 1000 rows
    if (data) headers['Content-Length'] = Buffer.byteLength(data);
    const req = https.request({ hostname: url.hostname, path: url.pathname + url.search, method, headers }, res => {
      let d = '';
      res.on('data', c => d += c);
      res.on('end', () => {
        if (res.statusCode >= 300) return reject(new Error(`Supabase ${method} ${url.pathname}: ${res.statusCode} ${d.slice(0, 300)}`));
        resolve(d ? JSON.parse(d) : null);
      });
    });
    req.setTimeout(timeoutMs, () => req.destroy(new Error(`Supabase ${method} ${url.pathname}: timeout`)));
    req.on('error', reject);
    if (data) req.write(data);
    req.end();
  });
}

async function supabaseAll(table, select, filter = '', order = 'id.asc') {
  const rows = [];
  for (let from = 0; ; from += 1000) {
    const page = await supabaseRequest('GET', `/rest/v1/${table}?select=${select}${filter}&order=${order}`, { range: `${from}-${from + 999}` });
    rows.push(...page);
    if (page.length < 1000) return rows;
  }
}

function ncbiPost(endpoint, params) {
  const body = new URLSearchParams({ db: 'pubmed', retmode: 'json', ...(process.env.NCBI_API_KEY ? { api_key: process.env.NCBI_API_KEY } : {}), ...params }).toString();
  return new Promise((resolve, reject) => {
    const req = https.request({ hostname: 'eutils.ncbi.nlm.nih.gov', path: `/entrez/eutils/${endpoint}.fcgi`, method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'Content-Length': Buffer.byteLength(body), 'User-Agent': 'research-digest-interest-drift/1.0' } }, res => {
      let d = ''; res.on('data', c => d += c);
      res.on('end', () => res.statusCode >= 300 ? reject(new Error(`${endpoint}: HTTP ${res.statusCode}`)) : resolve(d));
    });
    req.setTimeout(30000, () => req.destroy(new Error(`${endpoint}: timeout`)));
    req.on('error', reject);
    req.end(body);
  });
}

function createIO({ log = () => {} } = {}) {
  return {
    now: () => new Date(),
    readJson: (f, dflt) => { try { return JSON.parse(fs.readFileSync(f, 'utf8')); } catch (e) { if (e.code === 'ENOENT') return dflt; throw e; } },
    writeJsonAtomic: (f, obj) => { fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(`${f}.tmp`, JSON.stringify(obj, null, 2) + '\n'); fs.renameSync(`${f}.tmp`, f); },
    todayReport: (now) => findTodayReport(PATHS.runs, now),
    repairSidecar: (dryRun) => {
      if (!PATHS.repairCmd) return { skipped: 'DIGEST_ADDED_DATES_REPAIR_CMD not set' };
      const r = spawnSync(PATHS.repairCmd, ['--json', ...(dryRun ? ['--dry-run'] : [])], { encoding: 'utf8', timeout: 900000 });
      if (r.error || r.status !== 0) throw new Error(`sidecar repair failed: ${(r.error && r.error.message) || (r.stderr || r.stdout || '').slice(0, 300)}`);
      return JSON.parse(r.stdout);
    },
    loadSidecar: () => {
      if (!PATHS.sidecar) throw new Error('no date-added sidecar: set DIGEST_ADDED_DATES, or NAV_DIR / VAULT_DIR');
      return JSON.parse(fs.readFileSync(PATHS.sidecar, 'utf8'));
    },
    loadClusters: () => (PATHS.clusters ? parseClusters(PATHS.clusters) : new Map()),
    loadTopics: (p) => topicsMod.loadCanonical(p || undefined),
    sweeps: () => JOURNAL_SWEEPS,
    supabase: {
      saved: () => supabaseAll('papers', 'paper_id,pmid,doi'),
      digest: () => supabaseAll('digest_papers', 'paper_id,pmid,doi,batch,added_date,sonnet_relevance'),
      dismissed: () => supabaseAll('dismissed_batches', 'batch', '', 'batch.asc'),
      suggestions: (env) => supabaseAll('topic_suggestions', '*', `&env=eq.${encodeURIComponent(env)}`, 'created_at.asc'),
      insertIgnore: async (row) => {
        await supabaseRequest('POST', '/rest/v1/topic_suggestions?on_conflict=env,op_id', { body: row, prefer: 'resolution=ignore-duplicates,return=minimal' });
        const rows = await supabaseRequest('GET', `/rest/v1/topic_suggestions?env=eq.${encodeURIComponent(row.env)}&op_id=eq.${encodeURIComponent(row.op_id)}&select=*`);
        return rows[0] || null;
      },
      expire: async (row) => supabaseRequest('PATCH', `/rest/v1/topic_suggestions?id=eq.${row.id}&env=eq.${encodeURIComponent(row.env)}&status=eq.pending`, { body: { status: 'expired' }, prefer: 'return=minimal' }),
    },
    esearchUids: async (term, pmids) => {
      const uid = `(${pmids.map(p => `${p}[uid]`).join(' OR ')})`;
      let last;
      for (let attempt = 1; attempt <= 3; attempt++) {
        try {
          const r = JSON.parse(await ncbiPost('esearch', { term: `(${term}) AND ${uid}`, retmax: '10000' })).esearchresult || {};
          if (r.ERROR) throw new Error(r.ERROR);
          const ids = (r.idlist || []).map(String);
          if (Number(r.count) > ids.length) throw new Error('truncated');
          await pause(400);
          return ids;
        } catch (e) { last = e; await pause(1000 * attempt); }
      }
      throw last;
    },
    efetchTitles: async (pmids) => {
      const out = new Map();
      for (let i = 0; i < pmids.length; i += 200) {
        const xml = await ncbiPost('efetch', { id: pmids.slice(i, i + 200).join(','), retmode: 'xml' });
        for (const p of parsePubMedXML(xml)) out.set(p.pmid, { pmid: p.pmid, title: p.title, journal: p.journal, abstract: p.abstract, date: p.date });
        await pause(400);
      }
      return out;
    },
    callClaude: (prompt) => {
      const bin = process.env.CLAUDE_BIN || 'claude';
      // claude-p-lint: pattern-z
      const raw = execFileSync(bin, ['-p', '--model', process.env.DIGEST_MODEL || 'sonnet', '--effort', process.env.DIGEST_EFFORT || 'medium', '--output-format', 'json', ...CLAUDE_P_ZERO_TOOL_FLAGS],
        { input: prompt, encoding: 'utf8', timeout: 180000, maxBuffer: 10 * 1024 * 1024 });
      const obj = JSON.parse(raw);
      if (obj.is_error) throw new Error(`claude CLI error: ${String(obj.result || obj.subtype).slice(0, 200)}`);
      return { text: String(obj.result || '').trim(), models: Object.keys(obj.modelUsage || {}), costUsd: Number(obj.total_cost_usd) || 0 };
    },
    runCheck: (args) => topicCheck.runCheck(args),
    writeCheck,
    addTask: (name, description) => notify(name, description),
    log,
  };
}

// ── LLM prompts ───────────────────────────────────────────────────────────

function extractJsonValue(text) {
  const fenced = text.match(/```(?:json)?\s*\n?([\s\S]*?)```/);
  const raw = fenced ? fenced[1].trim() : text.trim();
  const start = Math.min(...['[', '{'].map(c => raw.indexOf(c)).filter(i => i >= 0));
  const end = Math.max(raw.lastIndexOf(']'), raw.lastIndexOf('}'));
  if (!Number.isFinite(start) || end < 0) throw new Error('no JSON in response');
  return JSON.parse(raw.slice(start, end + 1));
}

function groupingPrompt(papers) {
  return [
    'You group recently added research papers into themes. No tools; reason only over the text below.',
    'Return ONLY a JSON array: [{"theme": "short theme name", "pmids": ["..."]}]. A paper may appear in one theme only.',
    'Only create a theme when at least 3 papers clearly share a research topic a PubMed keyword search could target. Leave the rest out.',
    '',
    wrapUntrusted(papers.map(p => `PMID ${p.pmid}\nTitle: ${p.title}\nAbstract: ${(p.abstract || '(none)').slice(0, 700)}\n`).join('\n')),
  ].join('\n');
}

function draftingPrompt(doc, theme, papers) {
  const bullets = doc.topics.filter(t => t.status === 'active' && t.promptLine).map(t => `- ${t.promptLine}`).join('\n');
  const exampleSearch = doc.topics.find(t => t.status === 'active' && t.searches && t.searches.length)?.searches[0].term
    || '("example term"[tiab] OR synonym[tiab]) AND (context[tiab])';
  return [
    'You draft one new research-interest topic for a weekly PubMed literature digest. No tools; reason only over the text below.',
    'Return ONLY a JSON object: {"label": "...", "themeKey": "lower-kebab-slug", "promptLine": "...", "searches": [{"label": "...", "term": "..."}], "calibration": ["\\"Example paper title\\" -> Relevance: 7.0, Surprise: 4.0", "..."]}',
    '',
    'Rules:',
    '- promptLine is ONE bullet in the style of the existing FOCUS AREAS below: what counts, and what is LOW relevance (exclusion wording).',
    '- One or two PubMed searches using [tiab] field tags, balanced parentheses, broad enough to catch all the papers below, aiming at 5 to 60 hits a week. Look for the field\'s own vocabulary (animal work often avoids the headline term).',
    '- Search labels must be short and must not repeat: ' + topicsMod.searchesWithTopic(doc).map(s => s.label).join('; '),
    '- calibration: 2 or 3 example lines (title -> Relevance, Surprise) in the exact format shown, including one LOW example.',
    '',
    'Existing FOCUS AREAS (style reference):',
    bullets,
    '',
    `Example search term: ${exampleSearch}`,
    '',
    `Theme: ${theme}`,
    'Papers that triggered this theme (the search must catch these):',
    wrapUntrusted(papers.map(p => `PMID ${p.pmid}\nTitle: ${p.title}\nAbstract: ${(p.abstract || '(none)').slice(0, 900)}\n`).join('\n')),
  ].join('\n');
}

function validateDraft(d, doc) {
  if (!d || typeof d !== 'object') throw new Error('draft is not an object');
  if (typeof d.label !== 'string' || !d.label.trim()) throw new Error('draft.label missing');
  if (typeof d.promptLine !== 'string' || !d.promptLine.trim()) throw new Error('draft.promptLine missing');
  if (!Array.isArray(d.searches) || !d.searches.length) throw new Error('draft.searches missing');
  const labels = new Set(topicsMod.searchesWithTopic(doc).map(s => s.label));
  for (const s of d.searches) {
    if (typeof s.label !== 'string' || !s.label.trim() || typeof s.term !== 'string' || !s.term.trim()) throw new Error('draft search needs label and term');
    if (labels.has(s.label)) s.label = `${s.label} (drift)`;
  }
  const calibration = Array.isArray(d.calibration) ? d.calibration.filter(c => typeof c === 'string' && /-> Relevance: [\d.]+, Surprise: [\d.]+/.test(c)) : [];
  const themeKey = slugify(d.themeKey || d.label);
  const promptLine = d.promptLine.trim().replace(/^[-*•]\s+/, '');   // Sonnet sometimes returns the bullet itself
  return { id: themeKey, label: d.label.trim(), promptLine, searches: d.searches.map(s => ({ label: s.label.trim(), term: s.term.trim() })), calibration, themeKey, origin: 'suggestion' };
}

// ── The month ────────────────────────────────────────────────────────────────

async function runMonth({ io, env, dryRun = false, noLlm = false, force = false, topicsPath }) {
  const log = io.log;
  const now = io.now();
  const month = monthOf(now);
  const report = { month, env, dryRun, startedAt: now.toISOString(), llmCalls: 0, llmCostUsd: 0, suggestions: [], notes: [] };

  // 0. Eligibility
  const runsState = io.readJson(PATHS.driftRuns, { months: {} });
  const today = io.todayReport(now);
  const elig = decideEligibility({ runsState, todayReport: today && today.report, now, force });
  report.eligibility = { ...elig, todayRun: today ? today.dir : null };
  if (!elig.eligible && !dryRun) {
    log(`interest-drift: not eligible (${elig.reason}); nothing to do`);
    return report;
  }
  if (!elig.eligible) report.notes.push(`dry run proceeds although not eligible now (${elig.reason})`);
  if (!dryRun) {
    runsState.months[month] = { ...(runsState.months[month] || {}), status: 'started', startedAt: now.toISOString() };
    io.writeJsonAtomic(PATHS.driftRuns, runsState);
  }

  // 1. Inputs
  report.sidecarRepair = io.repairSidecar(dryRun);
  const doc = io.loadTopics(topicsPath);
  const sidecar = io.loadSidecar();
  const clusters = io.loadClusters();
  const [savedRows, digestRows, dismissedRows] = await Promise.all([io.supabase.saved(), io.supabase.digest(), io.supabase.dismissed()]);
  let suggestionRows;
  try {
    suggestionRows = await io.supabase.suggestions(env);
  } catch (e) {
    // Until the topic_suggestions table exists (schema.sql) the read fails.
    // A dry run proceeds with no decisions; a real run must not guess.
    if (!dryRun || !/topic_suggestions|42P01|404|406/.test(e.message)) throw e;
    suggestionRows = [];
    report.notes.push(`topic_suggestions unavailable (${e.message.slice(0, 120)}); dry run assumes no prior decisions`);
  }
  const saved = savedIdentity(savedRows);
  const dismissed = new Set(dismissedRows.map(r => r.batch));
  const counts = monthCounts(suggestionRows, month);
  report.inputs = { topics: doc.topics.length, sidecarEntries: Object.keys(sidecar).length, clusters: clusters.size, saved: savedRows.length, digestRows: digestRows.length, dismissedBatches: dismissed.size, suggestionRows: suggestionRows.length, monthCounts: counts };

  // Expire stale pending rows (60 days without a decision).
  const stale = suggestionRows.filter(r => r.status === 'pending' && daysBetween(r.created_at, now) >= RULES.pendingExpiryDays);
  report.expired = stale.map(r => r.id);
  if (!dryRun) for (const r of stale) await io.supabase.expire(r);

  // 2. Detection cohort and coverage
  const det = cohort(sidecar, RULES.detectionWindowDays, now, saved);
  const pmids = det.pmidBearing.map(p => p.pmid);
  const searches = coverageSearches(doc, io.sweeps(), suggestionRows, now);
  const coverage = await classifyCoverage(pmids, searches, io.esearchUids, log);
  const uncovered = pmids.filter(p => coverage.get(p).status === 'uncovered');
  const unknown = pmids.filter(p => coverage.get(p).status === 'unknown');
  report.cohort = {
    window: { days: det.windowDays, since: det.since }, pmidBearing: pmids.length, doiOnlyNotAssessed: det.doiOnly.map(p => ({ doi: p.doi, file: p.file, added: p.added })),
    digestSavesExcluded: det.digestSaves.length, coverageSearches: searches.length, covered: pmids.length - uncovered.length - unknown.length, uncovered, unknown,
    coveredBy: Object.fromEntries(pmids.filter(p => coverage.get(p).status === 'covered').map(p => [p, coverage.get(p).matches])),
    files: Object.fromEntries(det.pmidBearing.map(p => [p.pmid, p.file])),
  };

  // 3. Candidates
  const grouped = groupByClusters(uncovered, clusters);
  let candidates = grouped.candidates;
  report.grouping = { fromClusters: grouped.candidates.map(c => ({ theme: c.theme, pmids: c.pmids })), clusteredBelowTrigger: grouped.clusteredButBelow, unclustered: grouped.unclustered };
  const budget = { max: RULES.llmBudget, used: 0 };
  const titles = (uncovered.length && !noLlm) ? await io.efetchTitles(uncovered) : new Map();
  if (grouped.unclustered.length >= RULES.triggerCount && !noLlm) {
    const papers = grouped.unclustered.map(p => titles.get(p)).filter(Boolean);
    try {
      const res = io.callClaude(groupingPrompt(papers));
      budget.used++; report.llmCalls++; report.llmCostUsd += res.costUsd;
      const themes = extractJsonValue(res.text);
      for (const th of Array.isArray(themes) ? themes : []) {
        const ids = (th.pmids || []).map(String).filter(p => grouped.unclustered.includes(p));
        if (ids.length >= RULES.triggerCount) candidates.push({ theme: String(th.theme), source: 'sonnet', pmids: [...new Set(ids)] });
      }
      report.grouping.fromSonnet = candidates.filter(c => c.source === 'sonnet').map(c => ({ theme: c.theme, pmids: c.pmids }));
    } catch (e) {
      report.notes.push(`grouping call failed: ${e.message}`);
    }
  } else if (grouped.unclustered.length >= RULES.triggerCount) {
    report.notes.push(`${grouped.unclustered.length} unclustered uncovered papers not grouped (--no-llm)`);
  }
  const sup = suppressByOverlap(candidates, suggestionRows, now);
  report.suppressed = sup.dropped.map(c => ({ theme: c.theme, pmids: c.pmids, by: c.suppressedBy }));
  candidates = sup.kept;
  report.candidates = candidates.map(c => ({ theme: c.theme, source: c.source, pmids: c.pmids }));

  // 4. Draft, check, publish (caps and budget)
  let addsLeft = Math.max(0, RULES.maxAddsPerMonth - counts.adds);
  const acceptedUnapplied = suggestionRows.filter(r => r.kind === 'add' && r.status === 'accepted').map(r => ({ label: r.draft?.label || r.id, weeklyRate: Number(r.evidence?.weeklyVolume) || 0 }));
  const selectedThisRun = [];
  let checked = 0;
  report.drafts = [];
  for (const c of candidates) {
    if (addsLeft <= 0) { report.notes.push(`cap reached: ${RULES.maxAddsPerMonth} add rows this month`); break; }
    if (checked >= RULES.maxDraftsChecked) { report.notes.push(`checked ${RULES.maxDraftsChecked} drafts; stopping`); break; }
    if (noLlm) { report.notes.push(`would draft and check "${c.theme}" (--no-llm)`); continue; }
    if (budget.used + 1 + RULES.checkBudgetPerDraft > budget.max) { report.budgetExhausted = true; report.notes.push('LLM budget exhausted'); break; }
    const papers = c.pmids.map(p => titles.get(p)).filter(Boolean);
    let draft;
    try {
      const res = io.callClaude(draftingPrompt(doc, c.theme, papers));
      budget.used++; report.llmCalls++; report.llmCostUsd += res.costUsd;
      draft = validateDraft(extractJsonValue(res.text), doc);
    } catch (e) {
      report.drafts.push({ theme: c.theme, error: `drafting failed: ${e.message}` });
      continue;
    }
    checked++;
    const checkBudget = { max: budget.used + RULES.checkBudgetPerDraft, used: budget.used };
    const check = await io.runCheck({ draft, known: c.pmids, pending: [...acceptedUnapplied, ...selectedThisRun], topicsPath, budget: checkBudget, log });
    report.llmCalls += checkBudget.used - budget.used; budget.used = checkBudget.used;
    if (check.scoring && check.scoring.llmCostUsd) report.llmCostUsd += check.scoring.llmCostUsd;
    const checkFile = dryRun ? null : io.writeCheck(check, draft.themeKey);
    const covered = check.coverage ? check.coverage.covered.length : 0;
    const eligible = !check.errors.length && !check.warnings.length && covered >= 2;
    const entry = { theme: c.theme, themeKey: draft.themeKey, draft, weeklyRate: check.volume?.weeklyRate ?? null, covered, warnings: check.warnings, errors: check.errors, eligible, checkFile };
    report.drafts.push(entry);
    if (!eligible) continue;
    const evidence = {
      papers: c.pmids.map(p => ({ pmid: p, title: titles.get(p)?.title || null, file: report.cohort.files[p] || null })),
      weeklyVolume: check.volume.weeklyRate,
      sample: { random: check.scoring?.random?.summary || null, anchors: check.scoring?.anchors?.summary || null },
      doiOnlyNotAssessed: report.cohort.doiOnlyNotAssessed,
      checkFile,
      projectedIntake: check.intake,
      source: c.source,
    };
    const row = buildAddRow({ env, month, draft, themeKey: draft.themeKey, doc, triggerPmids: c.pmids, evidence });
    selectedThisRun.push({ label: draft.label, weeklyRate: check.volume.weeklyRate, pmids: check.population, weeks: check.weeks });
    if (dryRun) report.suggestions.push({ ...row, dryRun: true });
    else report.suggestions.push(await io.supabase.insertIgnore(row));
    addsLeft--;
  }

  // 5. Fading
  report.fading = [];
  let fadesLeft = Math.max(0, RULES.maxFadesPerMonth - counts.fades);
  const digestByPmid = new Map(digestRows.filter(r => r.pmid).map(r => [String(r.pmid), r]));
  const savedDigestIds = new Set();
  for (const r of digestRows) {
    const d = normalizeDoi(r.doi);
    if ((r.pmid && saved.pmids.has(String(r.pmid))) || (d && saved.dois.has(d))) savedDigestIds.add(r.paper_id);
  }
  for (const topic of doc.topics.filter(t => t.status === 'active')) {
    const window = fadeWindow(topic, suggestionRows, now);
    const base = { topic: topic.id, label: topic.label, window };
    if (!topic.searches.length) { report.fading.push({ ...base, ...fadeDecision({ topic, rows: suggestionRows, now, window, exposureCount: 0, exposureUnknown: false, savedAmong: 0, manualMatches: 0 }) }); continue; }
    const pre = fadeDecision({ topic, rows: suggestionRows, now, window, exposureCount: RULES.fadeMinExposures, exposureUnknown: false, savedAmong: 0, manualMatches: 0 });
    if (!pre.fade && /suppressed|window/.test(pre.reason)) { report.fading.push({ ...base, ...pre }); continue; }
    const shown = digestRows.filter(r => r.pmid && dismissed.has(r.batch) && Number(r.sonnet_relevance) >= RULES.displayCutoff && (batchDate(r) || '') >= window.start).map(r => String(r.pmid));
    let matched = new Set(), exposureUnknown = false;
    for (let i = 0; i < shown.length; i += RULES.uidChunk) {
      const chunk = shown.slice(i, i + RULES.uidChunk);
      for (const s of topic.searches) {
        try { for (const id of await io.esearchUids(s.term, chunk)) matched.add(id); } catch (e) { exposureUnknown = true; }
      }
    }
    const savedAmong = [...matched].filter(p => savedDigestIds.has(digestByPmid.get(p)?.paper_id)).length;
    let manualMatches = 0;
    if (!exposureUnknown && matched.size >= RULES.fadeMinExposures && savedAmong === 0) {
      const manual = cohort(sidecar, window.days, now, saved).pmidBearing.map(p => p.pmid);
      for (let i = 0; i < manual.length; i += RULES.uidChunk) {
        const chunk = manual.slice(i, i + RULES.uidChunk);
        for (const s of topic.searches) {
          try { manualMatches += (await io.esearchUids(s.term, chunk)).length; } catch (e) { exposureUnknown = true; }
        }
      }
    }
    const decision = fadeDecision({ topic, rows: suggestionRows, now, window, exposureCount: matched.size, exposureUnknown, savedAmong, manualMatches });
    const entry = { ...base, shown: shown.length, exposures: matched.size, savedAmong, manualMatches, ...decision };
    report.fading.push(entry);
    if (!decision.fade) continue;
    if (fadesLeft <= 0) { entry.note = 'cap reached: 1 fade row this month'; continue; }
    const evidence = { exposures: matched.size, saved: savedAmong, manualAdds: manualMatches, window, examples: [...matched].slice(0, 12).map(p => ({ pmid: p, relevance: digestByPmid.get(p)?.sonnet_relevance ?? null })) };
    const row = buildFadeRow({ env, month, topic, doc, triggerPmids: [...matched].slice(0, 100), evidence });
    if (dryRun) report.suggestions.push({ ...row, dryRun: true });
    else report.suggestions.push(await io.supabase.insertIgnore(row));
    fadesLeft--;
  }

  // 6. Record the month
  report.finishedAt = io.now().toISOString();
  report.llmCostUsd = Number(report.llmCostUsd.toFixed(2));
  if (!dryRun) {
    const state = io.readJson(PATHS.driftRuns, { months: {} });
    state.months[month] = { status: 'completed', startedAt: report.startedAt, finishedAt: report.finishedAt, suggestions: report.suggestions.length, llmCalls: report.llmCalls, budgetExhausted: !!report.budgetExhausted, error: null };
    io.writeJsonAtomic(PATHS.driftRuns, state);
  }
  return report;
}

function writeCheck(check, key) {
  fs.mkdirSync(PATHS.checks, { recursive: true });
  const stamp = new Date().toISOString().replace(/[-:]/g, '').slice(0, 15);
  const file = path.join(PATHS.checks, `${stamp}-drift-${key}.json`);
  fs.writeFileSync(file, JSON.stringify(check, null, 2));
  return path.basename(file);
}

function formatReport(r) {
  const L = [`# Interest drift ${r.month} (${r.env}${r.dryRun ? ', DRY RUN' : ''})`, ''];
  L.push(`Eligibility: ${r.eligibility.eligible ? 'eligible' : 'not eligible'} (${r.eligibility.reason}); today's run: ${r.eligibility.todayRun || 'none'}.`);
  if (!r.cohort) return L.join('\n');
  const c = r.cohort;
  L.push(`Inputs: ${r.inputs.topics} topics, ${r.inputs.sidecarEntries} sidecar entries, ${r.inputs.clusters} clusters, ${r.inputs.saved} saved, ${r.inputs.digestRows} digest rows, ${r.inputs.dismissedBatches} dismissed batches, ${r.inputs.suggestionRows} suggestion rows (this month: ${r.inputs.monthCounts.adds} adds, ${r.inputs.monthCounts.fades} fades).`);
  L.push('', `## Cohort (${c.window.days} days since ${c.window.since})`, '');
  L.push(`${c.pmidBearing} PMID-bearing manual/unknown adds (${c.digestSavesExcluded} digest saves excluded, ${c.doiOnlyNotAssessed.length} DOI-only not assessed); ${c.covered} covered by ${c.coverageSearches} searches, ${c.uncovered.length} uncovered, ${c.unknown.length} unknown.`);
  for (const p of c.uncovered) L.push(`- uncovered ${p}: ${c.files[p]}`);
  for (const p of c.unknown) L.push(`- unknown ${p}: ${c.files[p]}`);
  L.push('', '## Candidates', '');
  for (const g of r.grouping.fromClusters) L.push(`- cluster "${g.theme}": ${g.pmids.join(', ')}`);
  for (const g of r.grouping.fromSonnet || []) L.push(`- sonnet theme "${g.theme}": ${g.pmids.join(', ')}`);
  if (r.grouping.clusteredBelowTrigger.length) L.push(`- in clusters but below the trigger of ${RULES.triggerCount}: ${r.grouping.clusteredBelowTrigger.join(', ')}`);
  if (r.grouping.unclustered.length) L.push(`- unclustered: ${r.grouping.unclustered.join(', ')}`);
  for (const s of r.suppressed) L.push(`- suppressed "${s.theme}" (overlaps row ${s.by.id} ${s.by.status})`);
  if (!r.candidates.length && !r.suppressed.length) L.push('None.');
  L.push('', '## Drafts', '');
  for (const d of r.drafts) L.push(d.error ? `- ${d.theme}: ${d.error}` : `- ${d.theme} -> "${d.draft.label}": ${d.weeklyRate}/week, ${d.covered}/${d.draft ? 'n' : ''} covered, ${d.warnings.length} warning(s)${d.warnings.map(w => ` [${w.code}]`).join('')}, eligible ${d.eligible}`);
  if (!r.drafts.length) L.push('None.');
  L.push('', '## Fading', '');
  for (const f of r.fading) L.push(`- ${f.label}: ${f.fade ? 'FADE' : 'keep'} (${f.reason}${f.note ? `; ${f.note}` : ''})`);
  L.push('', '## Suggestions', '');
  for (const s of r.suggestions) L.push(`- ${s.kind} ${s.op_id}${s.dryRun ? ' (not written)' : ` id ${s.id}`}`);
  if (!r.suggestions.length) L.push('None: nothing to ask this month.');
  if (r.expired.length) L.push('', `Expired pending rows: ${r.expired.join(', ')}`);
  L.push('', `LLM calls ${r.llmCalls}, about $${r.llmCostUsd}${r.budgetExhausted ? ', budget exhausted' : ''}.`);
  for (const n of r.notes) L.push(`Note: ${n}`);
  return L.join('\n');
}

// ── CLI ──────────────────────────────────────────────────────────────────────

function ensureFlock() {
  if (process.env.INTEREST_DRIFT_FLOCK === '1') return;
  fs.mkdirSync(path.dirname(PATHS.driftLock), { recursive: true });
  const r = spawnSync('flock', ['-w', '600', PATHS.driftLock, process.execPath, ...process.argv.slice(1)], { stdio: 'inherit', env: { ...process.env, INTEREST_DRIFT_FLOCK: '1' } });
  process.exit(r.status === null ? 3 : r.status);
}

async function main() {
  const dryRun = process.argv.includes('--dry-run');
  const noLlm = process.argv.includes('--no-llm');
  const force = process.argv.includes('--force');
  const env = process.env.TOPIC_SUGGESTIONS_ENV || 'production';
  const i = process.argv.indexOf('--topics');
  const topicsPath = i >= 0 ? path.resolve(process.argv[i + 1]) : undefined;
  if (!dryRun) ensureFlock();
  const io = createIO({ log: m => console.error(m) });
  const month = monthOf(io.now());
  try {
    const report = await runMonth({ io, env, dryRun, noLlm, force, topicsPath });
    if (process.argv.includes('--json')) console.log(JSON.stringify(report, null, 2));
    else console.log(formatReport(report));
  } catch (err) {
    console.error(`interest-drift failed: ${err.stack || err.message}`);
    if (!dryRun) {
      const state = io.readJson(PATHS.driftRuns, { months: {} });
      state.months[month] = { ...(state.months[month] || {}), status: 'failed', finishedAt: new Date().toISOString(), error: String(err.message).slice(0, 500) };
      try {
        io.addTask(`Research digest - interest drift failed (${month})`, `interest-drift.js failed: ${err.message}. See the interest-drift log; re-run with bin/interest-drift.sh (add --force to ignore the month check).`);
      } catch (taskErr) {
        state.months[month].taskError = String(taskErr.message).slice(0, 300);
        console.error(`alert could not be delivered: ${taskErr.message}`);
      }
      io.writeJsonAtomic(PATHS.driftRuns, state);
    }
    process.exit(1);
  }
}

module.exports = {
  RULES, PATHS, monthOf, weeklyRunFinished, decideEligibility, findTodayReport, cohort, savedIdentity,
  coverageSearches, classifyCoverage, parseClusters, groupByClusters, suppressByOverlap, monthCounts,
  batchDate, fadeWindow, fadeDecision, opId, buildAddRow, buildFadeRow, validateDraft, extractJsonValue,
  groupingPrompt, draftingPrompt, createIO, runMonth, formatReport,
};

if (require.main === module) main();
