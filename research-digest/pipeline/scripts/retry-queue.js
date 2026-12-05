/**
 * retry-queue.js — durable retry state for candidates that were discovered but
 * not scored and written (added 2026-10-13).
 *
 * Why: discovery uses a 10-day PubMed window. A candidate lost to a failed or
 * incomplete Sonnet batch, an abort, or a Supabase write failure is outside the
 * window by the next Sunday and would never be seen again. The seen-set alone
 * cannot fix that, so recoverable work is persisted here, independent of the
 * discovery window, and re-scored first on the next run.
 *
 * Contract:
 *   - Items are keyed by kind ('papers' | 'grants') then id, so namespaces never collide.
 *   - The whole working set is persisted BEFORE scoring. An item is removed only
 *     after a valid below-threshold decision or an acknowledged Supabase upsert.
 *   - Writes are atomic (temp file + rename). A corrupt queue throws; it is never
 *     silently treated as empty.
 *   - One lock file serializes writers; a stale lock (older than LOCK_STALE_MS) is
 *     broken, because cron runs weekly and a crashed run must not block the next.
 *   - After MAX_ATTEMPTS failures an item is parked: payload retained, reported,
 *     not re-sent.
 */

'use strict';

const fs = require('fs');
const path = require('path');

const PIPELINE_DIR = path.resolve(__dirname, '..');
// DIGEST_RETRY_QUEUE overrides the location (tests point it at a temp dir).
const DEFAULT_PATH = process.env.DIGEST_RETRY_QUEUE || path.join(PIPELINE_DIR, 'data', 'retry-queue.json');
const KINDS = ['papers', 'grants'];
const MAX_ATTEMPTS = 4;
const LOCK_STALE_MS = 2 * 60 * 60 * 1000;

function emptyQueue() {
  return { version: 1, updated: null, papers: {}, grants: {} };
}

function assertKind(kind) {
  if (!KINDS.includes(kind)) throw new Error(`retry-queue: unknown kind "${kind}"`);
}

function load(queuePath = DEFAULT_PATH) {
  let raw;
  try {
    raw = fs.readFileSync(queuePath, 'utf8');
  } catch (e) {
    if (e.code === 'ENOENT') return emptyQueue();
    throw e;
  }
  let data;
  try {
    data = JSON.parse(raw);
  } catch (e) {
    throw new Error(`retry-queue: ${queuePath} is corrupt (${e.message}); refusing to treat it as empty`);
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error(`retry-queue: ${queuePath} has an unexpected shape`);
  }
  const q = emptyQueue();
  q.updated = data.updated || null;
  for (const kind of KINDS) {
    const bucket = data[kind];
    if (bucket && typeof bucket === 'object' && !Array.isArray(bucket)) q[kind] = bucket;
  }
  return q;
}

function save(queue, queuePath = DEFAULT_PATH) {
  const dir = path.dirname(queuePath);
  if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
  queue.updated = new Date().toISOString();
  const tmp = path.join(dir, `.retry-queue-${process.pid}-${Date.now()}.tmp`);
  fs.writeFileSync(tmp, JSON.stringify(queue, null, 1));
  fs.renameSync(tmp, queuePath);
}

function withLock(fn, queuePath = DEFAULT_PATH) {
  const lockPath = `${queuePath}.lock`;
  const dir = path.dirname(lockPath);
  if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
  let fd;
  try {
    fd = fs.openSync(lockPath, 'wx');
  } catch (e) {
    if (e.code !== 'EEXIST') throw e;
    const age = Date.now() - fs.statSync(lockPath).mtimeMs;
    if (age < LOCK_STALE_MS) {
      throw new Error(`retry-queue: ${lockPath} is held by another run (age ${Math.round(age / 1000)}s)`);
    }
    fs.unlinkSync(lockPath);
    fd = fs.openSync(lockPath, 'wx');
  }
  let released = false;
  const release = () => {
    if (released) return;
    released = true;
    try { fs.closeSync(fd); } catch { /* already closed */ }
    try { fs.unlinkSync(lockPath); } catch { /* already gone */ }
  };
  // An async fn may call process.exit() before its first await resolves
  // (e.g. the supabase-unconfigured path), so the exit hook is the backstop.
  process.once('exit', release);
  fs.writeSync(fd, String(process.pid));
  let result;
  try {
    result = fn();
  } catch (e) {
    release();
    throw e;
  }
  if (result && typeof result.then === 'function') {
    return result.finally(release);
  }
  release();
  return result;
}

// Persist candidates before scoring. Existing entries keep their attempt
// history; the payload is refreshed so a re-discovered paper carries current
// metadata. The original batch label is preserved once in originalBatch.
function upsertItems(queue, kind, items, reason = 'in-flight') {
  assertKind(kind);
  const now = new Date().toISOString();
  for (const item of items) {
    if (!item || item.id === undefined || item.id === null) continue;
    const id = String(item.id);
    const prev = queue[kind][id];
    queue[kind][id] = {
      payload: item,
      attempts: prev ? prev.attempts : 0,
      parked: prev ? prev.parked === true : false,
      firstQueued: prev ? prev.firstQueued : now,
      lastQueued: now,
      lastAttempt: prev ? prev.lastAttempt : null,
      lastError: prev ? prev.lastError : reason,
    };
    if (prev && prev.payload && prev.payload.originalBatch) {
      queue[kind][id].payload.originalBatch = prev.payload.originalBatch;
    }
  }
}

function removeItems(queue, kind, ids) {
  assertKind(kind);
  for (const id of ids) delete queue[kind][String(id)];
}

function recordAttempt(queue, kind, ids, error) {
  assertKind(kind);
  const now = new Date().toISOString();
  for (const rawId of ids) {
    const id = String(rawId);
    const e = queue[kind][id];
    if (!e) continue;
    e.attempts += 1;
    e.lastAttempt = now;
    e.lastError = String(error || 'unknown').slice(0, 300);
    if (e.attempts >= MAX_ATTEMPTS) e.parked = true;
  }
}

function activeItems(queue, kind) {
  assertKind(kind);
  return Object.values(queue[kind]).filter(e => !e.parked).map(e => e.payload);
}

function counts(queue, kind) {
  assertKind(kind);
  const all = Object.values(queue[kind]);
  const parked = all.filter(e => e.parked).length;
  return { total: all.length, active: all.length - parked, parked };
}

// Merge retry payloads into a freshly discovered candidate list. New discoveries
// win on id collision (they carry this week's metadata). Retried items are
// re-stamped to the current batch so they render under the week they finally
// land in; the week they were first found is kept in originalBatch.
function mergeRetries(candidates, retries, currentBatch) {
  const have = new Set(candidates.map(c => String(c.id)));
  const merged = candidates.slice();
  let added = 0;
  for (const r of retries) {
    const id = String(r.id);
    if (have.has(id)) continue;
    const item = { ...r, retried: true };
    if (currentBatch) {
      item.originalBatch = r.originalBatch || r.batch || null;
      item.batch = currentBatch;
      item.addedDate = currentBatch;
    }
    merged.push(item);
    have.add(id);
    added += 1;
  }
  return { merged, added };
}

module.exports = {
  DEFAULT_PATH,
  MAX_ATTEMPTS,
  LOCK_STALE_MS,
  emptyQueue,
  load,
  save,
  withLock,
  upsertItems,
  removeItems,
  recordAttempt,
  activeItems,
  counts,
  mergeRetries,
};
