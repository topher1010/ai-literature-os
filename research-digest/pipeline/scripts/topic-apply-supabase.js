/**
 * topic-apply-supabase.js — the weekly apply worker for accepted topic
 * suggestions. Invoked as `node topic-apply.js --from-supabase` by
 * bin/research-digest.sh (Step 0, `timeout 180`, before poll-journals) with
 * the topics flock held and DIGEST_RUN_DIR unset (see that script).
 *
 * Selects topic_suggestions rows with status = accepted and env =
 * TOPIC_SUGGESTIONS_ENV (default production) and, in created_at order:
 *   1. if the topics file's history already contains the row id as opId, only
 *      repair the acknowledgement (crash after rename, before ack);
 *   2. re-check: draft_hash matches the stored draft; balanced parentheses;
 *      prompt line present for an add; no topic id or search label collision for
 *      an add; for a fade the target topic exists and its contentHash equals
 *      target_topic_hash. base_config_version may differ (an unrelated hand edit
 *      is preserved); a failed check makes the row `stale` with the reason;
 *   3. apply through topic-apply.js's applyToFile (atomic tmp + rename, history
 *      with opId/before/after), which also confirms the file renders;
 *   4. acknowledge with a conditional PATCH status=eq.accepted -> applied /
 *      failed / stale. An ack failure leaves the row accepted; next week finds
 *      the opId in history and repairs the ack.
 *
 * No network call except Supabase (30 s per request); no LLM. The exit code
 * never stops the weekly run. `failed` and `stale` rows raise the alert
 * `Research digest - topic apply <status> (<id>)`; a Supabase outage or timeout
 * raises `Research digest - topic apply unavailable` and leaves rows accepted.
 * Alerts go through notify.js (DIGEST_ALERT_CMD).
 *
 * `--topics <path>` with a non-canonical path is refused unless `--env test
 * --suggestion-id <id>` are both given, so a test run can never touch the
 * production rows or the real topics file.
 */

'use strict';

const crypto = require('crypto');
const https = require('https');
const path = require('path');

const topicsMod = require('./topics');
const { applyToFile, historyHasOp, slugify, ApplyError } = require('./topic-apply');
const { balancedParentheses } = require('./topic-check');
const { notify } = require('./notify');
const sha256 = s => crypto.createHash('sha256').update(s).digest('hex');

// ── Pure checks ──────────────────────────────────────────────────────────────

function draftHash(draft) {
  return sha256(topicsMod.canonicalJSON(draft));
}

function rowToOperation(row) {
  if (row.kind === 'add') {
    const d = row.draft || {};
    return { kind: 'add', draft: { id: row.theme_key || slugify(d.label), label: d.label, promptLine: d.promptLine, searches: d.searches || [], calibration: d.calibration || [], origin: 'suggestion' } };
  }
  if (row.kind === 'fade') return { kind: 'fade', topic: row.topic_id };
  throw new ApplyError(`unknown suggestion kind "${row.kind}"`, 'bad-op');
}

// Returns { ok: true } or { ok: false, reason }.
function recheckRow(doc, row) {
  if (!row.draft || typeof row.draft !== 'object') return { ok: false, reason: 'row has no draft' };
  if (row.draft_hash !== draftHash(row.draft)) return { ok: false, reason: 'draft_hash does not match the stored draft' };
  for (const s of row.draft.searches || []) {
    if (!s || typeof s.term !== 'string' || !balancedParentheses(s.term)) return { ok: false, reason: `search "${s && s.label}" has unbalanced parentheses` };
  }
  if (row.kind === 'add') {
    if (!(row.draft.promptLine || '').trim()) return { ok: false, reason: 'add without a prompt line' };
    const id = row.theme_key || slugify(row.draft.label);
    if (doc.topics.some(t => t.id === id)) return { ok: false, reason: `topic id "${id}" already exists` };
    const labels = new Set(doc.topics.flatMap(t => (t.searches || []).map(s => s.label)));
    for (const s of row.draft.searches || []) if (labels.has(s.label)) return { ok: false, reason: `search label "${s.label}" already exists` };
    if (!(row.draft.searches || []).length) return { ok: false, reason: 'add without searches' };
    return { ok: true };
  }
  if (row.kind === 'fade') {
    const t = doc.topics.find(x => x.id === row.topic_id);
    if (!t) return { ok: false, reason: `target topic "${row.topic_id}" no longer exists` };
    if (topicsMod.topicHash(t) !== row.target_topic_hash) return { ok: false, reason: 'target topic changed since validation (hash mismatch)' };
    if (t.status !== 'active') return { ok: false, reason: `target topic is ${t.status}, not active` };
    return { ok: true };
  }
  return { ok: false, reason: `unknown kind "${row.kind}"` };
}

// ── Supabase client (30 s timeout, no merge-duplicates default) ──────────────

function makeClient({ timeoutMs = 30000 } = {}) {
  const base = process.env.SUPABASE_URL, key = process.env.SUPABASE_SERVICE_KEY;
  if (!base || !key) throw new Error('SUPABASE_URL and SUPABASE_SERVICE_KEY must be set');
  function request(method, urlPath, body, prefer) {
    const url = new URL(urlPath, base);
    const data = body ? JSON.stringify(body) : null;
    return new Promise((resolve, reject) => {
      const headers = { apikey: key, Authorization: `Bearer ${key}`, 'Content-Type': 'application/json' };
      if (prefer) headers.Prefer = prefer;
      if (data) headers['Content-Length'] = Buffer.byteLength(data);
      const req = https.request({ hostname: url.hostname, path: url.pathname + url.search, method, headers }, res => {
        let d = '';
        res.on('data', c => d += c);
        res.on('end', () => res.statusCode >= 300 ? reject(new Error(`Supabase ${method} ${url.pathname}: ${res.statusCode} ${d.slice(0, 300)}`)) : resolve(d ? JSON.parse(d) : null));
      });
      req.setTimeout(timeoutMs, () => req.destroy(new Error(`Supabase ${method} ${url.pathname}: timeout after ${timeoutMs} ms`)));
      req.on('error', reject);
      if (data) req.write(data);
      req.end();
    });
  }
  return {
    accepted: (env, suggestionId) => request('GET', `/rest/v1/topic_suggestions?select=*&env=eq.${encodeURIComponent(env)}&status=eq.accepted${suggestionId ? `&id=eq.${encodeURIComponent(suggestionId)}` : ''}&order=created_at.asc`),
    // Conditional: only an accepted row moves. Returns the updated rows (0 or 1).
    ack: (row, patch) => request('PATCH', `/rest/v1/topic_suggestions?id=eq.${encodeURIComponent(row.id)}&env=eq.${encodeURIComponent(row.env)}&status=eq.accepted`, patch, 'return=representation'),
  };
}

function defaultAddTask(name, description) {
  notify(name, description);
}

// ── Worker ───────────────────────────────────────────────────────────────────

// Returns { results: [{id, outcome, reason?}], unavailable?: string }.
async function processRows({ rows, topicsPath, client, addTask = defaultAddTask, by = 'topic-suggestion', now = new Date(), log = () => {} }) {
  const results = [];
  for (const row of rows) {
    const r = { id: row.id, kind: row.kind, outcome: null };
    results.push(r);
    let doc;
    try { doc = topicsMod.loadCanonical(topicsPath); } catch (e) {
      r.outcome = 'skipped'; r.reason = `topics file unreadable: ${e.message}`; log(r.reason); continue;
    }
    let status, error = null;
    if (historyHasOp(doc, row.id)) {
      status = 'applied'; r.outcome = 'ack-repaired'; r.reason = 'opId already in history';
    } else {
      const check = recheckRow(doc, row);
      if (!check.ok) {
        status = 'stale'; error = check.reason; r.outcome = 'stale'; r.reason = check.reason;
      } else {
        try {
          const applied = applyToFile({ topicsPath, op: rowToOperation(row), opId: row.id, by, date: now.toISOString().slice(0, 10) });
          topicsMod.loadCanonical(topicsPath);   // the written file loads and renders
          status = 'applied'; r.outcome = applied.status === 'already-applied' ? 'ack-repaired' : 'applied'; r.before = applied.before; r.after = applied.after;
        } catch (e) {
          status = 'failed'; error = `${e.code || e.name}: ${e.message}`.slice(0, 500); r.outcome = 'failed'; r.reason = error;
        }
      }
    }
    // Acknowledge (conditional on status=accepted). A failure leaves the row accepted.
    const patch = status === 'applied' ? { status, applied_at: now.toISOString(), error: null } : { status, error };
    try {
      const updated = await client.ack(row, patch);
      r.acked = Array.isArray(updated) && updated.length === 1;
      if (!r.acked) { r.ackNote = 'row was no longer accepted; nothing changed'; log(`ack for ${row.id}: ${r.ackNote}`); }
    } catch (e) {
      r.acked = false; r.ackError = e.message; log(`ack for ${row.id} failed: ${e.message} (row stays accepted; next run repairs)`);
    }
    if (status === 'failed' || status === 'stale') {
      try { addTask(`Research digest - topic apply ${status} (${row.id})`, `Suggestion ${row.id} (${row.kind}${row.theme_key ? ` ${row.theme_key}` : row.topic_id ? ` ${row.topic_id}` : ''}) was ${status}: ${error}. Review in Supabase topic_suggestions; re-check and add the topic by hand (pipeline/README.md, Adding a topic) if it is still wanted.`); }
      catch (e) { r.taskError = e.message; log(`task for ${row.id} failed: ${e.message}`); }
    }
    log(`${row.id} ${row.kind}: ${r.outcome}${r.reason ? ` (${r.reason})` : ''}${r.acked ? ', acked' : ''}`);
  }
  return { results };
}

function argValue(argv, name) {
  const i = argv.indexOf(name);
  return i >= 0 ? argv[i + 1] : null;
}

async function main({ argv = process.argv, topicsPath = topicsMod.CONFIG_PATH, client, addTask = defaultAddTask, log = m => console.error(m) } = {}) {
  const env = argValue(argv, '--env') || process.env.TOPIC_SUGGESTIONS_ENV || 'production';
  const suggestionId = argValue(argv, '--suggestion-id');
  if (path.resolve(topicsPath) !== topicsMod.CONFIG_PATH && !(env === 'test' && suggestionId)) {
    log('refused: --topics with a non-canonical path needs --env test --suggestion-id <id>');
    return 2;
  }
  let rows;
  try {
    client = client || makeClient();
    rows = await client.accepted(env, suggestionId);
  } catch (e) {
    log(`topic apply unavailable: ${e.message} (accepted rows stay accepted for next week)`);
    try { addTask('Research digest - topic apply unavailable', `topic-apply.js --from-supabase could not read topic_suggestions: ${e.message}. Accepted rows are untouched and will be applied next Sunday.`); }
    catch (te) { log(`task failed too: ${te.message}`); }
    console.log(JSON.stringify({ env, unavailable: e.message, results: [] }));
    return 0;
  }
  const { results } = await processRows({ rows, topicsPath, client, addTask, log });
  console.log(JSON.stringify({ env, topicsPath, rows: rows.length, results }, null, 2));
  return 0;
}

module.exports = { draftHash, rowToOperation, recheckRow, processRows, makeClient, main };
