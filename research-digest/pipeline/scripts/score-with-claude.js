#!/usr/bin/env node
/**
 * score-with-claude.js: LLM orchestration bridge
 *
 * Scores and summarizes the candidates that poll-journals.js / poll-grants.js
 * embedded into the run dir, using `claude -p`, then upserts to Supabase.
 *
 * Usage:
 *   node score-with-claude.js papers   # score $DIGEST_RUN_DIR/embedded-papers.json
 *   node score-with-claude.js grants   # score $DIGEST_RUN_DIR/embedded-grants.json
 *
 * Reliability contract (since October 2026):
 *   - The working candidate set (this run's discoveries plus active retries from
 *     data/retry-queue.json) is persisted to the retry queue BEFORE any scoring.
 *   - Each scoring response is validated against the batch: exactly the expected
 *     ids, finite scores in [1, 10]. Missing or invalid items stay queued.
 *   - An item leaves the queue only after a valid below-threshold decision or an
 *     acknowledged Supabase upsert. Aborts, crashes, and write failures leave it.
 *   - A run that retains retries reports `partial`, never unqualified `success`.
 *   - The resolved model ids and CLI cost come back from `--output-format json`
 *     and are written to run-report.json.
 *   - Every `claude -p` call runs with zero tools (claude-p-args.js) and wraps
 *     titles and abstracts in untrusted-content markers.
 *
 * Env: SUPABASE_URL, SUPABASE_SERVICE_KEY (required to write).
 *      CLAUDE_BIN (default `claude` on PATH). The Claude CLI uses its own
 *      login (subscription) or ANTHROPIC_API_KEY.
 *      DIGEST_MODEL (default `sonnet`; DIGEST_SCORING_MODEL is read as a
 *      fallback for older setups), DIGEST_EFFORT (default `medium`).
 *      DIGEST_SCORING_ABORT_THRESHOLD_PCT, DIGEST_SUMMARY_ABORT_THRESHOLD_PCT
 *      (default 50), DIGEST_GRANT_RELEVANCE_THRESHOLD (default 5.0),
 *      DIGEST_RETRY_QUEUE (retry queue path override, used by tests).
 */

'use strict';

const fs = require('fs');
const path = require('path');
const { execFileSync } = require('child_process');
const supabase = require('./supabase-client');
const runCtx = require('./digest-run');
const rq = require('./retry-queue');

const PIPELINE_DIR = path.resolve(__dirname, '..');
const SEEN_PMIDS_PATH  = path.join(PIPELINE_DIR, 'data', 'seen-pmids.json');
const SEEN_GRANTS_PATH = path.join(PIPELINE_DIR, 'data', 'seen-grants.json');

const { CLAUDE_P_ZERO_TOOL_FLAGS, wrapUntrusted } = require('./claude-p-args');
const {
  CONFIG,
  SCORING_PROMPT,
  SUMMARY_PROMPT,
  applyScores,
  selectPapers,
  applySummaries,
  formatScoringBatch,
  formatSummaryBatch,
  relevanceLabel,
  TOPICS,
} = require('./score-papers');
const topicsMod = require('./topics');

let GRANT_SCORING_PROMPT, GRANT_SUMMARY_PROMPT;
try {
  ({ GRANT_SCORING_PROMPT, GRANT_SUMMARY_PROMPT } = require('./poll-grants'));
} catch { /* grants module not available */ }

// The wrapper (bin/research-digest.sh) exports a resolved CLAUDE_BIN. Fall
// back to a PATH lookup; never hardcode a version-manager directory (a Node
// upgrade strands it, and cron does not load your shell profile).
const CLAUDE_BIN = process.env.CLAUDE_BIN || 'claude';
const MODEL = process.env.DIGEST_MODEL || process.env.DIGEST_SCORING_MODEL || 'sonnet';
const EFFORT = process.env.DIGEST_EFFORT || 'medium';

const SCORING_ABORT_PCT = parseFloat(process.env.DIGEST_SCORING_ABORT_THRESHOLD_PCT || '50');
const SUMMARY_ABORT_PCT = parseFloat(process.env.DIGEST_SUMMARY_ABORT_THRESHOLD_PCT || '50');

// Pure decision function — exported for tests. Returns true if the run should
// abort BEFORE writing anything to Supabase. Zero batches → false (nothing to
// score, not an error). NaN threshold → false (treat as misconfigured = open).
function decideAbort(failedBatches, totalBatches, thresholdPct) {
  if (!Number.isFinite(thresholdPct)) return false;
  if (totalBatches <= 0) return false;
  if (failedBatches <= 0) return false;
  const failurePct = (failedBatches / totalBatches) * 100;
  return failurePct > thresholdPct;
}

// Validate one scoring response against the batch that was sent.
// Returns { valid: {id -> {id, relevance, surprise, reason}}, missing, invalid, unexpected }.
// Pure; exported for tests.
function validateScores(batch, scores) {
  const expected = batch.map(p => String(p.id));
  const expectedSet = new Set(expected);
  const valid = {};
  const invalid = [];
  const unexpected = [];
  const seen = new Set();

  const inRange = (v) => Number.isFinite(v) && v >= 1 && v <= 10;

  if (Array.isArray(scores)) {
    for (const s of scores) {
      if (!s || (typeof s.id !== 'string' && typeof s.id !== 'number')) continue;
      const id = String(s.id);
      if (!expectedSet.has(id)) { unexpected.push(id); continue; }
      if (seen.has(id)) continue; // first occurrence wins
      const relevance = Number(s.relevance);
      const surprise = Number(s.surprise);
      if (inRange(relevance) && inRange(surprise)) {
        valid[id] = {
          id,
          relevance,
          surprise,
          reason: typeof s.reason === 'string' ? s.reason : '',
        };
      } else {
        invalid.push(id);
      }
      seen.add(id);
    }
  }

  const missing = expected.filter(id => !seen.has(id));
  return { valid, missing, invalid, unexpected };
}

// ── Claude CLI ───────────────────────────────────────────────────────────────

// Accumulated per process so the run report can record what actually ran.
const llmStats = { calls: 0, models: new Set(), costUsd: 0 };

function callClaude(prompt, timeoutMs = 120000) {
  // Zero tools: --tools "" removes the built-in tools and the two MCP flags
  // remove MCP tools. The call can only read the prompt and answer.
  // claude-p-lint: pattern-z
  const raw = execFileSync(
    CLAUDE_BIN,
    ['-p', '--model', MODEL, '--effort', EFFORT, '--output-format', 'json', ...CLAUDE_P_ZERO_TOOL_FLAGS],
    { input: prompt, encoding: 'utf8', timeout: timeoutMs, maxBuffer: 10 * 1024 * 1024 }
  );
  llmStats.calls += 1;
  let obj;
  try {
    obj = JSON.parse(raw);
  } catch {
    // Unexpected: the CLI did not return its JSON envelope. Treat the body as text.
    return String(raw).trim();
  }
  if (obj && typeof obj === 'object') {
    if (obj.modelUsage && typeof obj.modelUsage === 'object') {
      for (const k of Object.keys(obj.modelUsage)) llmStats.models.add(k);
    }
    if (Number.isFinite(obj.total_cost_usd)) llmStats.costUsd += obj.total_cost_usd;
    if (obj.is_error) throw new Error(`claude CLI error: ${String(obj.result || obj.subtype || 'unknown').slice(0, 200)}`);
    if (typeof obj.result === 'string') return obj.result.trim();
  }
  return String(raw).trim();
}

function llmReport() {
  return {
    model: MODEL,
    effort: EFFORT,
    modelsUsed: [...llmStats.models].sort(),
    llmCalls: llmStats.calls,
    llmCostUsd: Number(llmStats.costUsd.toFixed(4)),
  };
}

function extractJSON(text) {
  const fenced = text.match(/```(?:json)?\s*\n?([\s\S]*?)```/);
  const raw = fenced ? fenced[1].trim() : text.trim();
  const start = raw.indexOf('[');
  const end = raw.lastIndexOf(']');
  if (start === -1 || end === -1) throw new Error('No JSON array found in response');
  return JSON.parse(raw.slice(start, end + 1));
}

// ── Prompt builders ──────────────────────────────────────────────────────────

function scoreBatch(batch, scoringPrompt) {
  const formatted = formatScoringBatch(batch);
  const prompt = `${scoringPrompt}\n\nScore these ${batch.length} papers:\n\n${wrapUntrusted(formatted)}`;
  return extractJSON(callClaude(prompt));
}

function summarizeBatch(batch) {
  const formatted = formatSummaryBatch(batch);
  const prompt = `${SUMMARY_PROMPT}\n\nSummarize these ${batch.length} papers:\n\n${wrapUntrusted(formatted)}`;
  return extractJSON(callClaude(prompt));
}

function formatGrantBatch(batch, emptyAbstract) {
  return batch.map((g, i) =>
    `[${i+1}] ID: ${g.id}\nTitle: ${g.title || g.project_title}\nPI: ${g.contact_pi_name || g.pi || 'Unknown'}\nOrg: ${g.organization_name || g.org || ''}\nAbstract: ${(g.abstract_text || g.abstract || emptyAbstract).slice(0, 800)}`
  ).join('\n\n---\n\n');
}

function scoreGrantBatch(batch) {
  if (!GRANT_SCORING_PROMPT) throw new Error('Grant scoring prompt not available');
  const prompt = `${GRANT_SCORING_PROMPT}\n\nScore these ${batch.length} grants:\n\n${wrapUntrusted(formatGrantBatch(batch, '(no abstract)'))}`;
  return extractJSON(callClaude(prompt));
}

function summarizeGrantBatch(batch) {
  if (!GRANT_SUMMARY_PROMPT) throw new Error('Grant summary prompt not available');
  const prompt = `${GRANT_SUMMARY_PROMPT}\n\nSummarize these ${batch.length} grants:\n\n${wrapUntrusted(formatGrantBatch(batch, ''))}`;
  return extractJSON(callClaude(prompt));
}

// ── Shared scoring loop with validation + retry bookkeeping ──────────────────

// Scores `items` in batches. Valid scores are returned keyed by id. Missing,
// invalid, and whole-batch failures are recorded against the retry queue and
// the queue is saved after every batch so a crash mid-run loses nothing.
function scoreAll(kind, items, scorer, queue, label) {
  const allScores = {};
  const batchSize = CONFIG.scoringBatchSize;
  const totalBatches = Math.ceil(items.length / batchSize);
  let scoringFailed = 0;
  let missingTotal = 0;
  let invalidTotal = 0;

  console.log(`\nScoring ${items.length} ${label} in ${totalBatches} batches of ${batchSize}...`);

  for (let i = 0; i < items.length; i += batchSize) {
    const batch = items.slice(i, i + batchSize);
    const batchNum = Math.floor(i / batchSize) + 1;
    console.log(`  Batch ${batchNum}/${totalBatches} (${batch.length} ${label})...`);

    try {
      const scores = scorer(batch);
      const { valid, missing, invalid, unexpected } = validateScores(batch, scores);
      Object.assign(allScores, valid);
      if (missing.length) rq.recordAttempt(queue, kind, missing, 'missing from scoring response');
      if (invalid.length) rq.recordAttempt(queue, kind, invalid, 'invalid score in response');
      missingTotal += missing.length;
      invalidTotal += invalid.length;
      console.log(
        `    Got ${Object.keys(valid).length} valid scores` +
        (missing.length ? `, ${missing.length} missing` : '') +
        (invalid.length ? `, ${invalid.length} invalid` : '') +
        (unexpected.length ? `, ${unexpected.length} unexpected ids ignored` : '')
      );
    } catch (err) {
      scoringFailed += 1;
      rq.recordAttempt(queue, kind, batch.map(p => p.id), `batch error: ${err.message}`);
      console.error(`    ERROR in batch ${batchNum}: ${err.message}`);
    }
    rq.save(queue);
  }

  console.log(`\nTotal valid scores: ${Object.keys(allScores).length} (${scoringFailed}/${totalBatches} batches failed, ${missingTotal} missing, ${invalidTotal} invalid)`);
  return { allScores, totalBatches, scoringFailed, missingTotal, invalidTotal };
}

function abortRun(runDir, kind, queue, items, reason, extra) {
  // Everything still in flight is a failed attempt for this run.
  rq.recordAttempt(queue, kind, items.map(p => p.id), `run aborted: ${reason}`);
  rq.save(queue);
  runCtx.appendRunReport(runDir, {
    stage: 'score-with-claude',
    kind,
    result: 'abort',
    reason,
    ...extra,
    retryQueue: rq.counts(queue, kind),
    ...llmReport(),
  });
  process.exit(1);
}

// ── Main: Papers ─────────────────────────────────────────────────────────────

async function scorePapers() {
  const runDir = runCtx.getRunDir();
  const inputFile = path.join(runDir, 'embedded-papers.json');
  const queue = rq.load();
  const retries = rq.activeItems(queue, 'papers');

  let discovered = [];
  if (fs.existsSync(inputFile)) {
    discovered = JSON.parse(fs.readFileSync(inputFile, 'utf8'));
  } else {
    console.log(`No embedded papers found at ${inputFile}.`);
  }
  console.log(`\nLoaded ${discovered.length} embedding-ranked papers; ${retries.length} active retries in queue`);

  const today = new Date().toISOString().slice(0, 10);
  const { merged: papers, added: retriedCount } = rq.mergeRetries(discovered, retries, today);
  if (retriedCount) console.log(`Merged ${retriedCount} retry candidate(s) from previous runs`);

  if (papers.length === 0) {
    console.log('Nothing to score.');
    runCtx.appendRunReport(runDir, { stage: 'score-with-claude', kind: 'papers', result: 'nothing-to-score', retryQueue: rq.counts(queue, 'papers') });
    return;
  }

  // Persist the whole working set before any LLM call.
  rq.upsertItems(queue, 'papers', papers, 'in-flight');
  rq.save(queue);

  // Step 1: Score with validation
  const { allScores, totalBatches, scoringFailed, missingTotal, invalidTotal } =
    scoreAll('papers', papers, (b) => scoreBatch(b, SCORING_PROMPT), queue, 'papers');

  if (decideAbort(scoringFailed, totalBatches, SCORING_ABORT_PCT)) {
    console.error(`\n  [Abort] Scoring failure rate ${scoringFailed}/${totalBatches} exceeds threshold ${SCORING_ABORT_PCT}%.`);
    abortRun(runDir, 'papers', queue, papers, 'scoring_failure_rate',
      { candidates: papers.length, scoringBatches: totalBatches, scoringFailed, thresholdPct: SCORING_ABORT_PCT });
  }

  // Step 2: Apply scores and select. A valid below-threshold score is a final
  // decision: drop those from the retry queue now.
  const scored = applyScores(papers, allScores);
  const { selected } = selectPapers(scored);
  const decidedBelow = scored.filter(p => allScores[String(p.id)] && p.sonnetRelevance < CONFIG.relevanceThreshold);
  rq.removeItems(queue, 'papers', decidedBelow.map(p => p.id));
  rq.save(queue);
  console.log(`Selected ${selected.length} papers (${decidedBelow.length} scored below threshold and settled)`);

  // Step 3: Summaries (failure here does not lose the paper; it is upserted without one)
  const allSummaries = {};
  const summaryBatchSize = CONFIG.summaryBatchSize;
  const summaryBatches = Math.ceil(selected.length / summaryBatchSize);
  let summaryFailed = 0;

  console.log(`\nSummarizing ${selected.length} papers in ${summaryBatches} batches...`);
  for (let i = 0; i < selected.length; i += summaryBatchSize) {
    const batch = selected.slice(i, i + summaryBatchSize);
    const batchNum = Math.floor(i / summaryBatchSize) + 1;
    console.log(`  Summary batch ${batchNum}/${summaryBatches}...`);
    try {
      const summaries = summarizeBatch(batch);
      if (Array.isArray(summaries)) {
        for (const s of summaries) if (s && s.id) allSummaries[String(s.id)] = s;
      }
    } catch (err) {
      summaryFailed += 1;
      console.error(`    ERROR in summary batch ${batchNum}: ${err.message}`);
    }
  }

  if (decideAbort(summaryFailed, summaryBatches, SUMMARY_ABORT_PCT)) {
    console.error(`\n  [Abort] Summary failure rate ${summaryFailed}/${summaryBatches} exceeds threshold ${SUMMARY_ABORT_PCT}%.`);
    abortRun(runDir, 'papers', queue, selected, 'summary_failure_rate',
      { candidates: papers.length, selected: selected.length, summaryBatches, summaryFailed, thresholdPct: SUMMARY_ABORT_PCT });
  }

  const finalPapers = applySummaries(selected, allSummaries);

  // Step 4: Write to Supabase, then release the written items from the queue.
  if (!supabase.isConfigured()) {
    console.error('\n  [Supabase] Not configured — cannot write papers. Set SUPABASE_URL and SUPABASE_SERVICE_KEY.');
    runCtx.appendRunReport(runDir, { stage: 'score-with-claude', kind: 'papers', result: 'supabase-unconfigured', retryQueue: rq.counts(queue, 'papers') });
    process.exit(1);
  }
  if (finalPapers.length > 0) {
    await supabase.upsertPapers(finalPapers);
  }
  rq.removeItems(queue, 'papers', finalPapers.map(p => p.id));
  rq.save(queue);

  const committed = runCtx.commitSeen(runDir, 'pmids', SEEN_PMIDS_PATH);
  const retry = rq.counts(queue, 'papers');
  const partial = scoringFailed > 0 || summaryFailed > 0 || retry.active > 0;
  console.log(
    `\nWrote ${finalPapers.length} papers to Supabase` +
    (committed ? ' (seen-set committed)' : '') +
    (partial ? ` [partial: ${retry.active} retained for retry, ${retry.parked} parked]` : '')
  );
  runCtx.appendRunReport(runDir, {
    stage: 'score-with-claude',
    kind: 'papers',
    result: partial ? 'partial' : 'success',
    candidates: papers.length,
    retried: retriedCount,
    scoringBatches: totalBatches,
    scoringFailed,
    scoringMissing: missingTotal,
    scoringInvalid: invalidTotal,
    selected: selected.length,
    summaryBatches,
    summaryFailed,
    upserted: finalPapers.length,
    seenCommitted: committed,
    retryQueue: retry,
    ...configVersions(),
    ...llmReport(),
  });
}

// Run-level configuration record: which topics snapshot, scoring prompt and
// search set this run scored under. poll-journals
// is required here only for its exported lists (its main() is require.main-gated).
function configVersions() {
  try {
    const { PUBMED_SEARCHES, JOURNAL_SWEEPS } = require('./poll-journals');
    return {
      topicsHash: topicsMod.contentHash(TOPICS).slice(0, 12),
      scoringVersion: topicsMod.scoringVersion(SCORING_PROMPT, CONFIG).slice(0, 12),
      discoveryVersion: topicsMod.discoveryVersion(PUBMED_SEARCHES, JOURNAL_SWEEPS).slice(0, 12),
    };
  } catch (e) {
    return { topicsHash: topicsMod.contentHash(TOPICS).slice(0, 12), scoringVersion: topicsMod.scoringVersion(SCORING_PROMPT, CONFIG).slice(0, 12), discoveryVersion: null, configVersionError: e.message };
  }
}

// ── Main: Grants ─────────────────────────────────────────────────────────────

async function scoreGrants() {
  const runDir = runCtx.getRunDir();
  const inputFile = path.join(runDir, 'embedded-grants.json');
  const queue = rq.load();
  const retries = rq.activeItems(queue, 'grants');

  let discovered = [];
  if (fs.existsSync(inputFile)) {
    discovered = JSON.parse(fs.readFileSync(inputFile, 'utf8'));
  } else {
    console.log(`No embedded grants found at ${inputFile}.`);
  }
  console.log(`\nLoaded ${discovered.length} embedding-ranked grants; ${retries.length} active retries in queue`);

  const today = new Date().toISOString().slice(0, 10);
  const { merged: grants, added: retriedCount } = rq.mergeRetries(discovered, retries, today);
  if (retriedCount) console.log(`Merged ${retriedCount} retry candidate(s) from previous runs`);

  if (grants.length === 0) {
    console.log('Nothing to score.');
    runCtx.appendRunReport(runDir, { stage: 'score-with-claude', kind: 'grants', result: 'nothing-to-score', retryQueue: rq.counts(queue, 'grants') });
    return;
  }

  rq.upsertItems(queue, 'grants', grants, 'in-flight');
  rq.save(queue);

  const { allScores, totalBatches, scoringFailed, missingTotal, invalidTotal } =
    scoreAll('grants', grants, scoreGrantBatch, queue, 'grants');

  if (decideAbort(scoringFailed, totalBatches, SCORING_ABORT_PCT)) {
    console.error(`\n  [Abort] Grant scoring failure rate ${scoringFailed}/${totalBatches} exceeds threshold ${SCORING_ABORT_PCT}%.`);
    abortRun(runDir, 'grants', queue, grants, 'scoring_failure_rate',
      { candidates: grants.length, scoringBatches: totalBatches, scoringFailed, thresholdPct: SCORING_ABORT_PCT });
  }

  const grantThreshold = parseFloat(process.env.DIGEST_GRANT_RELEVANCE_THRESHOLD || '5.0');
  const scored = grants.map(g => {
    const s = allScores[String(g.id)];
    if (!s) return { ...g, scoringMethod: 'embedding-only' };
    const combined = CONFIG.combinedWeight.relevance * s.relevance + CONFIG.combinedWeight.surprise * s.surprise;
    return {
      ...g,
      sonnetRelevance: s.relevance,
      sonnetSurprise: s.surprise,
      sonnetCombined: parseFloat(combined.toFixed(2)),
      sonnetReason: s.reason,
      scoringMethod: 'full',
    };
  });

  const selected = scored.filter(g => typeof g.sonnetRelevance === 'number' && g.sonnetRelevance >= grantThreshold);
  selected.sort((a, b) => (b.sonnetRelevance - a.sonnetRelevance) || ((b.sonnetCombined || 0) - (a.sonnetCombined || 0)));
  for (const g of selected) g.relevance = relevanceLabel(g.sonnetRelevance);

  // Valid below-threshold decisions are final.
  const decidedBelow = scored.filter(g => allScores[String(g.id)] && g.sonnetRelevance < grantThreshold);
  rq.removeItems(queue, 'grants', decidedBelow.map(g => g.id));
  rq.save(queue);
  console.log(`Selected ${selected.length} grants (relevance >= ${grantThreshold}); ${decidedBelow.length} settled below threshold`);

  const allSummaries = {};
  const summaryBatchSize = CONFIG.summaryBatchSize;
  const summaryBatches = Math.ceil(selected.length / summaryBatchSize);
  let summaryFailed = 0;

  console.log(`\nSummarizing ${selected.length} grants in ${summaryBatches} batches...`);
  for (let i = 0; i < selected.length; i += summaryBatchSize) {
    const batch = selected.slice(i, i + summaryBatchSize);
    const batchNum = Math.floor(i / summaryBatchSize) + 1;
    console.log(`  Summary batch ${batchNum}/${summaryBatches}...`);
    try {
      const summaries = summarizeGrantBatch(batch);
      if (Array.isArray(summaries)) {
        for (const s of summaries) if (s && s.id) allSummaries[String(s.id)] = { summary: s.summary, whyItMatters: s.whyItMatters };
      }
    } catch (err) {
      summaryFailed += 1;
      console.error(`    ERROR in summary batch ${batchNum}: ${err.message}`);
    }
  }

  if (decideAbort(summaryFailed, summaryBatches, SUMMARY_ABORT_PCT)) {
    console.error(`\n  [Abort] Grant summary failure rate ${summaryFailed}/${summaryBatches} exceeds threshold ${SUMMARY_ABORT_PCT}%.`);
    abortRun(runDir, 'grants', queue, selected, 'summary_failure_rate',
      { candidates: grants.length, selected: selected.length, summaryBatches, summaryFailed, thresholdPct: SUMMARY_ABORT_PCT });
  }

  for (const g of selected) {
    const s = allSummaries[String(g.id)];
    if (s) { g.aiSummary = s.summary; g.whyItMatters = s.whyItMatters; }
  }

  if (!supabase.isConfigured()) {
    console.error('\n  [Supabase] Not configured; cannot write grants. Set SUPABASE_URL and SUPABASE_SERVICE_KEY.');
    runCtx.appendRunReport(runDir, { stage: 'score-with-claude', kind: 'grants', result: 'supabase-unconfigured', retryQueue: rq.counts(queue, 'grants') });
    process.exit(1);
  }
  if (selected.length > 0) {
    await supabase.upsertGrants(selected);
  }
  rq.removeItems(queue, 'grants', selected.map(g => g.id));
  rq.save(queue);

  // Zero selected after complete scoring is a valid outcome: every candidate was
  // decided. Only unscored grants remain in the retry queue.
  const committed = runCtx.commitSeen(runDir, 'grants', SEEN_GRANTS_PATH);
  const retry = rq.counts(queue, 'grants');
  const partial = scoringFailed > 0 || summaryFailed > 0 || retry.active > 0;
  const result = partial ? 'partial' : (selected.length === 0 ? 'no-grants-passed-threshold' : 'success');
  console.log(
    `\nWrote ${selected.length} grants to Supabase` +
    (committed ? ' (seen-set committed)' : '') +
    (partial ? ` [partial: ${retry.active} retained for retry, ${retry.parked} parked]` : '')
  );
  runCtx.appendRunReport(runDir, {
    stage: 'score-with-claude',
    kind: 'grants',
    result,
    candidates: grants.length,
    retried: retriedCount,
    scoringBatches: totalBatches,
    scoringFailed,
    scoringMissing: missingTotal,
    scoringInvalid: invalidTotal,
    selected: selected.length,
    summaryBatches,
    summaryFailed,
    upserted: selected.length,
    seenCommitted: committed,
    retryQueue: retry,
    ...llmReport(),
  });
}

// ── Entry point ──────────────────────────────────────────────────────────────

if (require.main === module) {
  const mode = process.argv[2];
  const run = mode === 'papers' ? scorePapers : mode === 'grants' ? scoreGrants : null;
  if (!run) {
    console.error('Usage: node score-with-claude.js <papers|grants>');
    process.exit(1);
  }
  // Serialize queue writers across the two stages and any manual run.
  rq.withLock(() => run().catch(err => { console.error(err); process.exit(1); }));
}

module.exports = { decideAbort, validateScores, scoreAll, extractJSON };
