#!/usr/bin/env node
/**
 * topic-check.js — validate a draft topic before it enters config/topics.json.
 * Used by hand when adding a topic (pipeline/README.md, Adding a topic) and by
 * the monthly drift detector (interest-drift.js).
 *
 * Given a draft (prompt line plus searches) and optional known PMIDs it reports:
 *   1. Volume    PubMed hits per week by Entrez date over the last N weeks (26),
 *                deduplicated by PMID across the draft's searches, and the
 *                weekly rate.
 *   2. Coverage  which known PMIDs the searches match, with no date window
 *                (`(term) AND (pmid[uid] OR ...)`). An esearch error or a
 *                truncated result marks those PMIDs `unknown`, never `uncovered`.
 *   3. Sample scoring  ~45 seeded-random hits from the window plus the known
 *                papers, scored with the DRAFT prompt (current prompt with the
 *                draft line and calibration inserted). Random and anchor results
 *                are reported separately. `claude -p` with zero tools (claude-p-args.js),
 *                pure helpers only; score-with-claude's run() is never called.
 *   4. Warnings  unbalanced parentheses; > 100 or < 1 a week; a search with no
 *                prompt line; projected intake over 400 against the irreversible
 *                500 topByEmbedding cut (baseline = mean candidates of the last
 *                4 weekly run reports + every new search's first 10-day poll,
 *                cumulative over accepted-unapplied rows and drafts already
 *                selected in the same monthly run).
 *
 * Output: a JSON file (seed, population, sample, date boundaries, exact prompt
 * and its hash, model id, per-paper scores, warnings) plus a readable summary.
 * It never writes the topics file, the vault, Supabase or the task scheduler.
 * Network retries are bounded (3 per request); LLM calls are capped (6 per check).
 *
 * Usage:
 *   node topic-check.js --draft draft.json [--known 1,2,3] [--out DIR] [--seed N]
 *        [--sample 45] [--weeks 26] [--no-llm] [--topics PATH]
 *        [--pending pending.json | --pending-from-supabase] [--baseline N] [--json]
 *
 *   draft.json: { "id": "slug", "label": "...", "promptLine": "...",
 *                 "searches": [{ "label": "...", "term": "..." }], "calibration": ["..."] }
 *   pending.json: [{ "label": "...", "weeklyRate": 12.5, "pmids": ["..."]? }] — other new
 *                 searches that will start polling at the same time (cumulative capacity).
 */

'use strict';

const crypto = require('crypto');
const fs = require('fs');
const https = require('https');
const path = require('path');
const { execFileSync } = require('child_process');

const topicsMod = require('./topics');
const { CLAUDE_P_ZERO_TOOL_FLAGS, wrapUntrusted } = require('./claude-p-args');

// Lazy requires. score-papers, score-with-claude and poll-journals all call
// topics.loadForRun() when they load, which copies topics.json into
// $DIGEST_RUN_DIR as this run's snapshot. The weekly apply step
// (topic-apply-supabase.js) requires this module only for
// balancedParentheses(). With eager requires, that step snapshotted the
// topics file BEFORE applying an accepted topic, and the run that followed
// polled and scored without the topic it had just added. bin/research-digest.sh
// also unsets DIGEST_RUN_DIR for that step; this keeps the module safe either way.
const lazy = {};
const scorePapers = () => lazy.sp || (lazy.sp = require('./score-papers'));
const scoreWithClaude = () => lazy.swc || (lazy.swc = require('./score-with-claude'));
const pollJournals = () => lazy.pj || (lazy.pj = require('./poll-journals'));

const PIPELINE_DIR = path.resolve(__dirname, '..');
const RUNS_DIR = path.join(PIPELINE_DIR, 'runs');
const DEFAULT_OUT = path.join(PIPELINE_DIR, 'data', 'topic-checks');

const LIMITS = {
  weeklyHigh: 100,
  weeklyLow: 1,
  intakeWarn: 400,
  get topByEmbedding() { return scorePapers().CONFIG.topByEmbedding; },   // 500, the irreversible cut
  maxLlmCalls: 6,
  retries: 3,
};

const CLAUDE_BIN = process.env.CLAUDE_BIN || 'claude';
const MODEL = process.env.DIGEST_MODEL || 'sonnet';
const EFFORT = process.env.DIGEST_EFFORT || 'medium';

const sha256 = s => crypto.createHash('sha256').update(s).digest('hex');
const pause = ms => new Promise(r => setTimeout(r, ms));
const isoDate = d => d.toISOString().slice(0, 10);
const pubmedDate = iso => iso.replace(/-/g, '/');

// ── Pure helpers (exported for tests) ────────────────────────────────────────

function balancedParentheses(term) {
  let depth = 0;
  for (const ch of term) {
    if (ch === '(') depth++;
    else if (ch === ')') { depth--; if (depth < 0) return false; }
  }
  return depth === 0;
}

// Deterministic PRNG (mulberry32) so a check can be re-run with the same seed.
function mulberry32(seed) {
  let a = seed >>> 0;
  return function () {
    a = (a + 0x6D2B79F5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function sampleIds(population, n, seed) {
  const arr = [...population].sort();
  const rnd = mulberry32(seed);
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(rnd() * (i + 1));
    [arr[i], arr[j]] = [arr[j], arr[i]];
  }
  return arr.slice(0, n);
}

// Week windows, newest first: [{ index, from, to }] with inclusive ISO dates.
function weekWindows(weeks, now = new Date()) {
  const out = [];
  for (let i = 0; i < weeks; i++) {
    const to = new Date(now); to.setUTCDate(to.getUTCDate() - 7 * i);
    const from = new Date(to); from.setUTCDate(from.getUTCDate() - 6);
    out.push({ index: i, from: isoDate(from), to: isoDate(to) });
  }
  return out;
}

// Projected per-run candidate count under the expanded configuration.
// baseline: mean candidates per weekly run (journal sweeps + searches + bioRxiv,
// after seen-set dedupe). newSearches: [{ label, weeklyRate, pmids?: iterable,
// weeks?: number }] — every search that is new relative to the running
// configuration. New searches are estimated over the real polling window
// (PUBMED_RELDAYS, 10 days by default), because their first poll has no earlier overlap
// for the seen-set to absorb. The union of new searches is deduplicated by
// PMID where populations are available (same window length).
function projectIntake(baseline, newSearches, reldays = pollJournals().PUBMED_RELDAYS) {
  const withSets = newSearches.filter(s => s.pmids && s.weeks);
  const without = newSearches.filter(s => !(s.pmids && s.weeks));
  let weekly = 0;
  const byWeeks = new Map();
  for (const s of withSets) {
    if (!byWeeks.has(s.weeks)) byWeeks.set(s.weeks, new Set());
    for (const p of s.pmids) byWeeks.get(s.weeks).add(String(p));
  }
  for (const [weeks, set] of byWeeks) weekly += set.size / weeks;
  for (const s of without) weekly += Number(s.weeklyRate) || 0;
  const firstPoll = weekly * reldays / 7;
  const projected = (baseline ?? 0) + firstPoll;
  return {
    baseline,
    newWeekly: round1(weekly),
    firstPollEstimate: round1(firstPoll),
    projected: baseline === null || baseline === undefined ? null : round1(projected),
    reldays,
  };
}

function round1(n) { return Math.round(n * 10) / 10; }

// Warnings for a draft given its measurements. Any warning makes the draft
// ineligible for automatic suggestion and must be shown by the skill.
function draftWarnings({ draft, weeklyRate, intake }) {
  const warnings = [];
  for (const s of draft.searches || []) {
    if (!balancedParentheses(s.term)) warnings.push({ code: 'unbalanced-parentheses', message: `search "${s.label}" has unbalanced parentheses` });
  }
  if ((draft.searches || []).length && !(draft.promptLine || '').trim()) {
    warnings.push({ code: 'no-prompt-line', message: 'a search with no prompt line: its papers would score low and be marked seen forever' });
  }
  if (weeklyRate !== null && weeklyRate !== undefined) {
    if (weeklyRate > LIMITS.weeklyHigh) warnings.push({ code: 'volume-high', message: `about ${round1(weeklyRate)} papers a week, above ${LIMITS.weeklyHigh}` });
    if (weeklyRate < LIMITS.weeklyLow) warnings.push({ code: 'volume-low', message: `about ${round1(weeklyRate)} papers a week, below ${LIMITS.weeklyLow}` });
  }
  if (intake) {
    if (intake.projected === null) warnings.push({ code: 'intake-unknown', message: 'no weekly run reports found to estimate current intake' });
    else if (intake.projected > LIMITS.intakeWarn) {
      warnings.push({ code: 'intake-over-400', message: `projected ${intake.projected} candidates on the first poll (baseline ${intake.baseline} + ${intake.firstPollEstimate} new over ${intake.reldays} days) against the irreversible ${LIMITS.topByEmbedding} embedding cut` });
    }
  }
  return warnings;
}

// Mean candidates per weekly run over the last n run reports. Backfill runs
// (pubmedWindow "edat since ...") and runs without a poll-journals sources
// block are skipped.
function baselineCandidates(runsDir = RUNS_DIR, n = 4) {
  if (!fs.existsSync(runsDir)) return { baseline: null, runs: [] };
  const dirs = fs.readdirSync(runsDir).filter(d => /^\d{8}T\d{6}/.test(d)).sort().reverse();
  const runs = [];
  for (const d of dirs) {
    if (runs.length >= n) break;
    const file = path.join(runsDir, d, 'run-report.json');
    if (!fs.existsSync(file)) continue;
    let report;
    try { report = JSON.parse(fs.readFileSync(file, 'utf8')); } catch { continue; }
    // Run reports carry `sources` per channel; older reports carry the same
    // total as `collected` on the embedded event (all candidates after seen-set dedupe).
    const ev = (report.events || []).filter(e => e.stage === 'poll-journals' && (e.sources || Number.isFinite(e.collected))).pop();
    if (!ev) continue;
    if (typeof ev.pubmedWindow === 'string' && ev.pubmedWindow.startsWith('edat since')) continue;
    if (ev.only) continue;   // --only backfills are not weekly runs
    const s = ev.sources;
    const candidates = s ? (s.journals || 0) + (s.pubmed || 0) + (s.biorxiv || 0) : ev.collected;
    runs.push({ run: d, candidates, basis: s ? 'sources' : 'collected' });
  }
  if (!runs.length) return { baseline: null, runs };
  return { baseline: round1(runs.reduce((a, r) => a + r.candidates, 0) / runs.length), runs };
}

// Build the draft prompt: the current topics with the draft inserted as an
// active topic (replacing a same-id topic, for re-checks). Throws if the
// result does not validate (duplicate search label, bad id, ...).
function draftDocument(doc, draft) {
  const maxOrder = Math.max(0, ...doc.topics.flatMap(t => t.searches.map(s => s.order)));
  const id = draft.id || slugify(draft.label);
  const topic = {
    id,
    label: draft.label || id,
    status: 'active',
    ...(draft.promptLine ? { promptLine: draft.promptLine } : {}),
    searches: (draft.searches || []).map((s, i) => ({ label: s.label, term: s.term, order: maxOrder + 1 + i })),
    ...(draft.calibration && draft.calibration.length ? { calibration: draft.calibration } : {}),
    ...(draft.allowNoPromptLine ? { allowNoPromptLine: true } : {}),
    origin: draft.origin || 'manual',
    added: isoDate(new Date()),
    history: [],
  };
  const next = { ...doc, topics: [...doc.topics.filter(t => t.id !== id), topic] };
  topicsMod.validate(next);
  return { doc: next, topic };
}

function slugify(s) {
  return String(s || 'draft').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60) || 'draft';
}

function scoreSummary(results) {
  const scored = results.filter(r => typeof r.relevance === 'number');
  const rel = scored.map(r => r.relevance).sort((a, b) => a - b);
  const bins = { '<3.0': 0, '3.x': 0, '4.x': 0, '5.x': 0, '6.x': 0, '7+': 0 };
  for (const r of rel) {
    if (r < 3) bins['<3.0']++; else if (r < 4) bins['3.x']++; else if (r < 5) bins['4.x']++;
    else if (r < 6) bins['5.x']++; else if (r < 7) bins['6.x']++; else bins['7+']++;
  }
  return {
    scored: scored.length,
    errors: results.length - scored.length,
    atOrAbove30: rel.filter(r => r >= 3).length,
    atOrAbove45: rel.filter(r => r >= 4.5).length,
    min: rel[0] ?? null,
    median: rel.length ? rel[Math.floor(rel.length / 2)] : null,
    max: rel[rel.length - 1] ?? null,
    bins,
    top: scored.sort((a, b) => b.relevance - a.relevance).slice(0, 10).map(r => ({ pmid: r.pmid, relevance: r.relevance, title: r.title, reason: r.reason })),
  };
}

// ── PubMed (bounded retries, polite pacing) ──────────────────────────────────

function ncbiPost(endpoint, params) {
  const body = new URLSearchParams({ db: 'pubmed', retmode: 'json', ...(process.env.NCBI_API_KEY ? { api_key: process.env.NCBI_API_KEY } : {}), ...params }).toString();
  return new Promise((resolve, reject) => {
    const req = https.request({
      hostname: 'eutils.ncbi.nlm.nih.gov', path: `/entrez/eutils/${endpoint}.fcgi`, method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'Content-Length': Buffer.byteLength(body), 'User-Agent': 'research-digest-topic-check/1.0' },
    }, res => {
      let d = '';
      res.on('data', c => d += c);
      res.on('end', () => {
        if (res.statusCode >= 300) return reject(new Error(`${endpoint}: HTTP ${res.statusCode} ${d.slice(0, 200)}`));
        resolve(d);
      });
    });
    req.setTimeout(30000, () => req.destroy(new Error(`${endpoint}: timeout`)));
    req.on('error', reject);
    req.end(body);
  });
}

async function withRetries(fn, label, attempts = LIMITS.retries, log = () => {}) {
  let last;
  for (let i = 1; i <= attempts; i++) {
    try { return await fn(); } catch (e) {
      last = e;
      log(`  ${label}: attempt ${i}/${attempts} failed: ${e.message}`);
      if (i < attempts) await pause(1000 * i);
    }
  }
  throw last;
}

async function esearch(term, extra = {}, log) {
  const text = await withRetries(() => ncbiPost('esearch', { term, retmax: '5000', ...extra }), `esearch ${term.slice(0, 40)}`, LIMITS.retries, log);
  const r = JSON.parse(text).esearchresult || {};
  if (r.ERROR) throw new Error(`esearch error: ${r.ERROR}`);
  const ids = (r.idlist || []).map(String);
  const count = Number(r.count) || ids.length;
  await pause(400);
  return { ids, count, truncated: count > ids.length };
}

async function efetchPapers(pmids, log) {
  const out = [];
  for (let i = 0; i < pmids.length; i += 200) {
    const chunk = pmids.slice(i, i + 200);
    const xml = await withRetries(() => ncbiPost('efetch', { id: chunk.join(','), retmode: 'xml' }), `efetch ${chunk.length}`, LIMITS.retries, log);
    for (const p of pollJournals().parsePubMedXML(xml)) out.push({ id: p.pmid, pmid: p.pmid, title: p.title, journal: p.journal, abstract: p.abstract, date: p.date });
    await pause(400);
  }
  return out;
}

// ── Claude (no tools, pure helpers, schema-validated) ────────────────────────

function callClaude(prompt, { bin = CLAUDE_BIN, model = MODEL, effort = EFFORT, timeoutMs = 180000 } = {}) {
  // claude-p-lint: pattern-z
  const raw = execFileSync(bin, ['-p', '--model', model, '--effort', effort, '--output-format', 'json', ...CLAUDE_P_ZERO_TOOL_FLAGS],
    { input: prompt, encoding: 'utf8', timeout: timeoutMs, maxBuffer: 10 * 1024 * 1024 });
  let obj;
  try { obj = JSON.parse(raw); } catch { return { text: String(raw).trim(), models: [], costUsd: 0 }; }
  const models = obj && obj.modelUsage && typeof obj.modelUsage === 'object' ? Object.keys(obj.modelUsage) : [];
  if (obj && obj.is_error) throw new Error(`claude CLI error: ${String(obj.result || obj.subtype || 'unknown').slice(0, 200)}`);
  return { text: typeof obj?.result === 'string' ? obj.result.trim() : String(raw).trim(), models, costUsd: Number(obj?.total_cost_usd) || 0 };
}

// Scores `papers` in batches with `prompt`. Returns per-paper results; a
// response that does not parse as the scoring schema is an error for its batch,
// never a zero. Stops at the call budget and marks the rest `skipped`.
function scoreSample(papers, prompt, budget, opts = {}) {
  const call = opts.call || callClaude;
  const { CONFIG, formatScoringBatch } = scorePapers();
  const { extractJSON, validateScores } = scoreWithClaude();
  const batchSize = CONFIG.scoringBatchSize;
  const results = [];
  const models = new Set();
  let calls = 0, costUsd = 0;
  for (let i = 0; i < papers.length; i += batchSize) {
    const batch = papers.slice(i, i + batchSize);
    if (calls >= budget.max - budget.used) {
      for (const p of batch) results.push({ pmid: p.pmid, title: p.title, skipped: 'llm-budget' });
      continue;
    }
    const text = `${prompt}\n\nScore these ${batch.length} papers:\n\n${wrapUntrusted(formatScoringBatch(batch))}`;
    let res;
    try {
      res = call(text, opts);
    } catch (e) {
      calls++;   // the call was attempted and counts against the budget
      for (const p of batch) results.push({ pmid: p.pmid, title: p.title, error: `batch error: ${e.message.slice(0, 200)}` });
      continue;
    }
    calls++;
    costUsd += res.costUsd || 0;
    for (const m of res.models || []) models.add(m);
    try {
      // Anything that does not parse as the scoring schema is an error, not a zero.
      const { valid, missing, invalid } = validateScores(batch, extractJSON(res.text));
      for (const p of batch) {
        const v = valid[String(p.id)];
        if (v) results.push({ pmid: p.pmid, title: p.title, relevance: v.relevance, surprise: v.surprise, reason: v.reason });
        else results.push({ pmid: p.pmid, title: p.title, error: missing.includes(String(p.id)) ? 'missing from response' : invalid.includes(String(p.id)) ? 'invalid score' : 'not scored' });
      }
    } catch (e) {
      for (const p of batch) results.push({ pmid: p.pmid, title: p.title, error: `batch error: ${e.message.slice(0, 200)}` });
    }
  }
  budget.used += calls;
  return { results, calls, models: [...models].sort(), costUsd: Number(costUsd.toFixed(4)) };
}

// ── The check ────────────────────────────────────────────────────────────────

async function runCheck({ draft, known = [], weeks = 26, sampleSize = 45, seed, topicsPath, pending = [], baseline, noLlm = false, now = new Date(), log = () => {}, budget }) {
  budget = budget || { max: LIMITS.maxLlmCalls, used: 0 };
  seed = Number.isInteger(seed) ? seed : (crypto.randomBytes(4).readUInt32LE(0) % 1e9);
  const doc = topicsPath ? topicsMod.loadCanonical(topicsPath) : topicsMod.loadCanonical();
  const out = {
    checkedAt: now.toISOString(),
    draft,
    seed,
    weeks,
    baseConfigVersion: topicsMod.contentHash(doc),
    errors: [],
    warnings: [],
  };

  // Draft prompt first: an invalid draft is an error, not a result.
  let draftDoc;
  try {
    draftDoc = draftDocument(doc, draft);
  } catch (e) {
    out.errors.push({ code: 'invalid-draft', message: e.message });
    return out;
  }
  const prompt = topicsMod.buildScoringPrompt(draftDoc.doc);
  out.prompt = { text: prompt, sha256: sha256(prompt), scoringVersion: topicsMod.scoringVersion(prompt, scorePapers().CONFIG) };
  out.topic = draftDoc.topic;

  // 1. Volume by week, deduplicated by PMID across the draft's searches.
  const windows = weekWindows(weeks, now);
  const weekly = [];
  const population = new Set();
  let volumeUnknown = false;
  for (const w of windows) {
    const ids = new Set();
    let truncated = false, error = null;
    for (const s of draft.searches || []) {
      try {
        const r = await esearch(s.term, { datetype: 'edat', mindate: pubmedDate(w.from), maxdate: pubmedDate(w.to) }, log);
        for (const id of r.ids) ids.add(id);
        if (r.truncated) truncated = true;
      } catch (e) { error = e.message; volumeUnknown = true; }
    }
    for (const id of ids) population.add(id);
    weekly.push({ ...w, count: ids.size, truncated, error });
  }
  const counted = weekly.filter(w => !w.error);
  const weeklyRate = counted.length ? round1(population.size / counted.length) : null;
  const recent = counted.slice(0, 8);
  out.volume = {
    window: { from: windows[windows.length - 1].from, to: windows[0].to, datetype: 'edat' },
    weekly,
    uniquePmids: population.size,
    weeklyRate,
    recentWeeklyRate: recent.length ? round1(recent.reduce((a, w) => a + w.count, 0) / recent.length) : null,
    unknown: volumeUnknown,
  };
  out.population = [...population].sort();

  // 2. Coverage of known PMIDs, no date window; errors/truncation -> unknown.
  const knownIds = [...new Set(known.map(k => String(k).replace(/\D/g, '')).filter(Boolean))];
  const coverage = { known: knownIds, covered: [], uncovered: [], unknown: [], bySearch: {} };
  if (knownIds.length) {
    const covered = new Set();
    let unknownAll = false;
    for (const s of draft.searches || []) {
      const uid = `(${knownIds.map(p => `${p}[uid]`).join(' OR ')})`;
      try {
        const r = await esearch(`(${s.term}) AND ${uid}`, { retmax: '10000' }, log);
        if (r.truncated) { unknownAll = true; coverage.bySearch[s.label] = { error: 'truncated' }; continue; }
        coverage.bySearch[s.label] = r.ids.filter(id => knownIds.includes(id));
        for (const id of coverage.bySearch[s.label]) covered.add(id);
      } catch (e) {
        unknownAll = true;
        coverage.bySearch[s.label] = { error: e.message };
      }
    }
    for (const id of knownIds) {
      if (covered.has(id)) coverage.covered.push(id);
      else if (unknownAll) coverage.unknown.push(id);
      else coverage.uncovered.push(id);
    }
  }
  out.coverage = coverage;

  // 3. Sample scoring: random hits (known excluded) plus the known papers.
  const randomPool = out.population.filter(p => !knownIds.includes(p));
  const sample = sampleIds(randomPool, Math.min(sampleSize, randomPool.length), seed);
  out.sample = { random: sample, anchors: knownIds, size: sample.length };
  if (!noLlm) {
    const papers = await efetchPapers([...sample, ...knownIds], log);
    const byId = new Map(papers.map(p => [p.pmid, p]));
    const randomPapers = sample.map(id => byId.get(id)).filter(Boolean);
    const anchorPapers = knownIds.map(id => byId.get(id)).filter(Boolean);
    const r1 = scoreSample(randomPapers, prompt, budget);
    const r2 = scoreSample(anchorPapers, prompt, budget);
    out.scoring = {
      model: { requested: MODEL, effort: EFFORT, used: [...new Set([...r1.models, ...r2.models])].sort() },
      llmCalls: r1.calls + r2.calls,
      llmCostUsd: Number((r1.costUsd + r2.costUsd).toFixed(2)),
      budget: { ...budget },
      random: { results: r1.results, summary: scoreSummary(r1.results) },
      anchors: { results: r2.results, summary: scoreSummary(r2.results) },
    };
  } else {
    out.scoring = { skipped: '--no-llm' };
  }

  // 4. Warnings, including cumulative projected intake.
  const base = baseline !== undefined && baseline !== null ? { baseline, runs: [] } : baselineCandidates();
  const newSearches = [
    { label: draft.label, weeklyRate, pmids: out.population, weeks: counted.length || weeks },
    ...pending.map(p => ({ label: p.label, weeklyRate: p.weeklyRate, pmids: p.pmids, weeks: p.weeks })),
  ];
  out.intake = { ...projectIntake(base.baseline, newSearches), baselineRuns: base.runs, pending: pending.map(p => ({ label: p.label, weeklyRate: p.weeklyRate })) };
  out.warnings = draftWarnings({ draft, weeklyRate, intake: out.intake });
  if (volumeUnknown) out.warnings.push({ code: 'volume-unknown', message: 'one or more weekly esearch calls failed; the weekly rate excludes them' });
  out.eligibleForAutoSuggest = out.errors.length === 0 && out.warnings.length === 0 && (knownIds.length === 0 || coverage.covered.length >= 2);
  return out;
}

// ── Readable summary ─────────────────────────────────────────────────────────

function formatSummary(out) {
  const L = [];
  L.push(`# Topic check: ${out.draft.label || out.draft.id}`, '');
  if (out.errors.length) {
    for (const e of out.errors) L.push(`ERROR ${e.code}: ${e.message}`);
    return L.join('\n');
  }
  L.push(`Prompt line: ${out.draft.promptLine || '(none)'}`);
  for (const s of out.draft.searches || []) L.push(`Search "${s.label}": ${s.term}`);
  L.push('', `## Volume (${out.volume.window.from} to ${out.volume.window.to}, Entrez date)`, '');
  L.push(`${out.volume.uniquePmids} unique PMIDs over ${out.weeks} weeks: about ${out.volume.weeklyRate} a week (last 8 weeks ${out.volume.recentWeeklyRate}).`);
  L.push('Weekly, newest first: ' + out.volume.weekly.map(w => `${w.count}${w.truncated ? '+' : ''}${w.error ? '?' : ''}`).join(' '));
  if (out.coverage.known.length) {
    L.push('', '## Coverage of known papers', '');
    L.push(`${out.coverage.covered.length} of ${out.coverage.known.length} covered` +
      (out.coverage.uncovered.length ? `; uncovered: ${out.coverage.uncovered.join(', ')}` : '') +
      (out.coverage.unknown.length ? `; unknown (esearch error or truncation): ${out.coverage.unknown.join(', ')}` : ''));
  }
  if (out.scoring && !out.scoring.skipped) {
    const show = (name, s) => {
      L.push('', `## Sample scores: ${name} (${s.summary.scored} scored, ${s.summary.errors} errors)`, '');
      L.push(`At or above 3.0: ${s.summary.atOrAbove30}; at or above 4.5: ${s.summary.atOrAbove45}; min ${s.summary.min}, median ${s.summary.median}, max ${s.summary.max}.`);
      L.push('Bins: ' + Object.entries(s.summary.bins).map(([k, v]) => `${k} ${v}`).join(', '));
      for (const t of s.summary.top) L.push(`- ${t.relevance} ${t.title.slice(0, 90)} (${t.pmid}) — ${t.reason}`);
    };
    show('random hits', out.scoring.random);
    if (out.sample.anchors.length) show('known papers', out.scoring.anchors);
    L.push('', `Model ${out.scoring.model.used.join(', ') || out.scoring.model.requested}, ${out.scoring.llmCalls} calls, about $${out.scoring.llmCostUsd} API-equivalent.`);
  } else {
    L.push('', 'Sample scoring skipped (--no-llm).');
  }
  L.push('', '## Projected intake', '');
  if (out.intake.projected === null) L.push('No weekly run reports to estimate the baseline.');
  else L.push(`Baseline ${out.intake.baseline} candidates per run (${out.intake.baselineRuns.map(r => r.candidates).join(', ')}) + ${out.intake.firstPollEstimate} new over the first ${out.intake.reldays}-day poll = ${out.intake.projected} (warn above ${LIMITS.intakeWarn}, cut at ${LIMITS.topByEmbedding}).` +
    (out.intake.pending.length ? ` Includes pending new searches: ${out.intake.pending.map(p => `${p.label} ${p.weeklyRate}/wk`).join('; ')}.` : ''));
  L.push('', '## Warnings', '');
  if (!out.warnings.length) L.push('None.');
  for (const w of out.warnings) L.push(`- ${w.code}: ${w.message}`);
  L.push('', `Eligible for automatic suggestion: ${out.eligibleForAutoSuggest ? 'yes' : 'no'}. Seed ${out.seed}. Prompt sha256 ${out.prompt.sha256.slice(0, 12)}.`);
  return L.join('\n');
}

// ── CLI ──────────────────────────────────────────────────────────────────────

function argValue(name) {
  const i = process.argv.indexOf(name);
  return i >= 0 ? process.argv[i + 1] : null;
}

async function fetchPendingFromSupabase() {
  const base = process.env.SUPABASE_URL, key = process.env.SUPABASE_SERVICE_KEY;
  if (!base || !key) throw new Error('SUPABASE_URL and SUPABASE_SERVICE_KEY must be set for --pending-from-supabase');
  const env = process.env.TOPIC_SUGGESTIONS_ENV || 'production';
  const url = new URL(`/rest/v1/topic_suggestions?select=id,draft,evidence&kind=eq.add&status=eq.accepted&env=eq.${encodeURIComponent(env)}`, base);
  const body = await new Promise((resolve, reject) => {
    const req = https.get({ hostname: url.hostname, path: url.pathname + url.search, headers: { apikey: key, Authorization: `Bearer ${key}` } }, res => {
      let d = ''; res.on('data', c => d += c); res.on('end', () => res.statusCode >= 300 ? reject(new Error(`GET topic_suggestions: ${res.statusCode} ${d.slice(0, 200)}`)) : resolve(d));
    });
    req.setTimeout(30000, () => req.destroy(new Error('timeout')));
    req.on('error', reject);
  });
  return JSON.parse(body).map(r => ({ label: r.draft?.label || r.id, weeklyRate: Number(r.evidence?.weeklyVolume) || 0 }));
}

async function main() {
  const draftFile = argValue('--draft');
  if (!draftFile) {
    console.error('Usage: node topic-check.js --draft draft.json [--known 1,2,3] [--out DIR] [--seed N] [--sample 45] [--weeks 26] [--no-llm] [--topics PATH] [--pending FILE | --pending-from-supabase] [--baseline N] [--json]');
    process.exit(2);
  }
  const draft = JSON.parse(fs.readFileSync(draftFile, 'utf8'));
  const known = (argValue('--known') || '').split(/[,\s]+/).filter(Boolean);
  let pending = [];
  if (argValue('--pending')) pending = JSON.parse(fs.readFileSync(argValue('--pending'), 'utf8'));
  else if (process.argv.includes('--pending-from-supabase')) pending = await fetchPendingFromSupabase();
  const out = await runCheck({
    draft, known,
    weeks: Number(argValue('--weeks')) || 26,
    sampleSize: Number(argValue('--sample')) || 45,
    seed: argValue('--seed') !== null ? Number(argValue('--seed')) : undefined,
    topicsPath: argValue('--topics') || undefined,
    pending,
    baseline: argValue('--baseline') !== null ? Number(argValue('--baseline')) : undefined,
    noLlm: process.argv.includes('--no-llm'),
    log: m => console.error(m),
  });
  const outDir = argValue('--out') || DEFAULT_OUT;
  fs.mkdirSync(outDir, { recursive: true });
  const stamp = new Date().toISOString().replace(/[-:]/g, '').slice(0, 15);
  const file = path.join(outDir, `${stamp}-${slugify(draft.id || draft.label)}.json`);
  fs.writeFileSync(file, JSON.stringify(out, null, 2));
  out.outputFile = file;
  if (process.argv.includes('--json')) console.log(JSON.stringify(out, null, 2));
  else { console.log(formatSummary(out)); console.log(`\nFull output: ${file}`); }
  if (out.errors.length) process.exit(1);
}

module.exports = {
  LIMITS,
  balancedParentheses,
  mulberry32,
  sampleIds,
  weekWindows,
  projectIntake,
  draftWarnings,
  baselineCandidates,
  draftDocument,
  scoreSample,
  scoreSummary,
  formatSummary,
  runCheck,
  slugify,
};

if (require.main === module) {
  main().catch(err => { console.error(err); process.exit(1); });
}
