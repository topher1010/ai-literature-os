#!/usr/bin/env node
/**
 * topic-apply.js — the deterministic writer for config/topics.json.
 * Never edit topics.json by hand once it is in use; this is the only writer.
 *
 * Adds, edits, fades, retires or reactivates a topic:
 *   - every operation has an opId (a suggestion id, or manual-<timestamp>);
 *   - writers are serialized with an exclusive flock(1) on config/topics.lock
 *     (the CLI re-executes itself under `flock -w 120`);
 *   - the file is loaded through topics.loadCanonical (never a run snapshot),
 *     the change is applied in memory, re-validated and both outputs rendered,
 *     then written to topics.json.tmp and renamed over topics.json;
 *   - the history entry is {date, change, by, opId, before, after} where
 *     before/after are contentHash prefixes (history excluded, so `after` is
 *     recomputable from the written file);
 *   - if the file's history already contains opId the operation is a no-op that
 *     reports "already applied" (idempotent retry);
 *   - an active topic with searches and no prompt line is refused unless --force.
 *
 * Usage:
 *   node topic-apply.js add        --draft draft.json [--op-id ID] [--by NAME] [--topics PATH] [--force] [--dry-run]
 *   node topic-apply.js edit       --topic ID --patch patch.json  [...]
 *   node topic-apply.js fade       --topic ID [...]
 *   node topic-apply.js retire     --topic ID [...]
 *   node topic-apply.js reactivate --topic ID [...]
 *   node topic-apply.js --from-supabase [--env test --suggestion-id ID --topics PATH]
 *
 * draft.json: { id?, label, promptLine?, searches: [{label, term}], calibration?: [] }
 * patch.json: any of { label, promptLine, searches, calibration } (replaces the field)
 */

'use strict';

const fs = require('fs');
const path = require('path');
const { spawnSync } = require('child_process');

const topicsMod = require('./topics');

const KINDS = ['add', 'edit', 'fade', 'retire', 'reactivate'];
const isoToday = () => new Date().toISOString().slice(0, 10);

class ApplyError extends Error {
  constructor(msg, code = 'apply-error') { super(msg); this.name = 'ApplyError'; this.code = code; }
}

// ── Pure operation (exported for tests) ──────────────────────────────────────

function clone(v) { return JSON.parse(JSON.stringify(v)); }

function findTopic(doc, id) {
  const t = doc.topics.find(x => x.id === id);
  if (!t) throw new ApplyError(`topic "${id}" does not exist`, 'unknown-topic');
  return t;
}

function nextOrder(doc) {
  return Math.max(0, ...doc.topics.flatMap(t => (t.searches || []).map(s => s.order))) + 1;
}

// Returns a new document with the operation applied (no history entry yet).
function applyOperation(doc, op) {
  const next = clone(doc);
  switch (op.kind) {
    case 'add': {
      const d = op.draft || {};
      const id = d.id || slugify(d.label);
      if (next.topics.some(t => t.id === id)) throw new ApplyError(`topic id "${id}" already exists`, 'id-collision');
      const labels = new Set(next.topics.flatMap(t => (t.searches || []).map(s => s.label)));
      for (const s of d.searches || []) {
        if (labels.has(s.label)) throw new ApplyError(`search label "${s.label}" already exists`, 'label-collision');
      }
      let order = nextOrder(next);
      const topic = {
        id,
        label: d.label || id,
        status: d.status || 'active',
        ...(d.promptLine ? { promptLine: d.promptLine } : {}),
        searches: (d.searches || []).map(s => ({ label: s.label, term: s.term, order: order++ })),
        ...(d.calibration && d.calibration.length ? { calibration: d.calibration } : {}),
        ...(d.allowNoPromptLine || op.force ? { allowNoPromptLine: true } : {}),
        origin: d.origin || 'manual',
        added: d.added || isoToday(),
        history: [],
      };
      next.topics.push(topic);
      return { doc: next, topicId: id, change: `added topic "${topic.label}" (${topic.searches.length} search${topic.searches.length === 1 ? '' : 'es'}${topic.promptLine ? ', prompt line' : ', no prompt line'})` };
    }
    case 'edit': {
      const t = findTopic(next, op.topic);
      const p = op.patch || {};
      const changed = [];
      if (p.label !== undefined) { t.label = p.label; changed.push('label'); }
      if (p.promptLine !== undefined) { if (p.promptLine === null) delete t.promptLine; else t.promptLine = p.promptLine; changed.push('promptLine'); }
      if (p.calibration !== undefined) { if (p.calibration === null) delete t.calibration; else t.calibration = p.calibration; changed.push('calibration'); }
      if (p.searches !== undefined) {
        const others = new Set(next.topics.filter(x => x.id !== t.id).flatMap(x => (x.searches || []).map(s => s.label)));
        for (const s of p.searches) if (others.has(s.label)) throw new ApplyError(`search label "${s.label}" already exists on another topic`, 'label-collision');
        const existing = new Map((t.searches || []).map(s => [s.label, s.order]));
        let order = nextOrder(next);
        t.searches = p.searches.map(s => ({ label: s.label, term: s.term, order: existing.has(s.label) ? existing.get(s.label) : order++ }));
        changed.push('searches');
      }
      if (op.force) t.allowNoPromptLine = true;
      return { doc: next, topicId: t.id, change: `edited ${changed.join(', ') || 'nothing'}` };
    }
    case 'fade':
    case 'retire':
    case 'reactivate': {
      const t = findTopic(next, op.topic);
      const to = op.kind === 'fade' ? 'fading' : op.kind === 'retire' ? 'retired' : 'active';
      const from = t.status;
      t.status = to;
      if (op.force) t.allowNoPromptLine = true;
      return { doc: next, topicId: t.id, change: `status ${from} -> ${to}` };
    }
    default:
      throw new ApplyError(`unknown operation "${op.kind}"`, 'bad-op');
  }
}

function slugify(s) {
  return String(s || 'topic').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60) || 'topic';
}

function historyHasOp(doc, opId) {
  return doc.topics.some(t => (t.history || []).some(h => h.opId === opId));
}

// ── File application (atomic; caller holds the lock) ─────────────────────────

// Returns { status: 'applied' | 'already-applied' | 'dry-run', opId, topicId, before, after, change }.
function applyToFile({ topicsPath = topicsMod.CONFIG_PATH, op, opId, by = 'claude-code', dryRun = false, date = isoToday() }) {
  if (!opId) throw new ApplyError('opId is required', 'bad-op');
  const doc = topicsMod.loadCanonical(topicsPath);
  if (historyHasOp(doc, opId)) {
    return { status: 'already-applied', opId, before: topicsMod.contentHash(doc).slice(0, 12), after: topicsMod.contentHash(doc).slice(0, 12) };
  }
  const before = topicsMod.contentHash(doc);
  const { doc: next, topicId, change } = applyOperation(doc, op);
  topicsMod.validate(next);                       // throws: collisions, the no-prompt-line rule, bad shapes
  const after = topicsMod.contentHash(next);
  const target = next.topics.find(t => t.id === topicId);
  target.history = [...(target.history || []), { date, change, by, opId, before: before.slice(0, 12), after: after.slice(0, 12) }];
  topicsMod.validate(next);                       // history entry shape; renders both outputs again
  if (topicsMod.contentHash(next) !== after) throw new ApplyError('history write changed the content hash (bug)', 'hash-mismatch');
  if (dryRun) return { status: 'dry-run', opId, topicId, before: before.slice(0, 12), after: after.slice(0, 12), change, doc: next };

  const tmp = `${topicsPath}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(next, null, 2) + '\n');
  // Confirm the bytes on disk load and render before they replace the live file.
  topicsMod.loadCanonical(tmp);
  fs.renameSync(tmp, topicsPath);
  return { status: 'applied', opId, topicId, before: before.slice(0, 12), after: after.slice(0, 12), change };
}

// ── flock(1) wrapper ─────────────────────────────────────────────────────────

// Re-executes the current process under `flock -w 120 <lock>` unless already
// inside it. Returns only when this process holds the lock.
function ensureFlock(lockPath, waitSeconds = 120) {
  if (process.env.TOPIC_APPLY_FLOCK === '1') return;
  fs.mkdirSync(path.dirname(lockPath), { recursive: true });
  const r = spawnSync('flock', ['-w', String(waitSeconds), lockPath, process.execPath, ...process.argv.slice(1)], {
    stdio: 'inherit', env: { ...process.env, TOPIC_APPLY_FLOCK: '1' },
  });
  if (r.error) { console.error(`flock unavailable: ${r.error.message}`); process.exit(3); }
  process.exit(r.status === null ? 3 : r.status);
}

function lockPathFor(topicsPath) {
  return topicsPath === topicsMod.CONFIG_PATH ? topicsMod.LOCK_PATH : `${topicsPath}.lock`;
}

// ── CLI ──────────────────────────────────────────────────────────────────────

function argValue(name) {
  const i = process.argv.indexOf(name);
  return i >= 0 ? process.argv[i + 1] : null;
}

function readJsonArg(name) {
  const f = argValue(name);
  if (!f) throw new ApplyError(`${name} FILE is required`, 'usage');
  return JSON.parse(fs.readFileSync(f, 'utf8'));
}

function manualMain() {
  const kind = process.argv[2];
  if (!KINDS.includes(kind)) {
    console.error(`Usage: node topic-apply.js <${KINDS.join('|')}> [--draft FILE | --topic ID [--patch FILE]] [--op-id ID] [--by NAME] [--topics PATH] [--force] [--dry-run]\n       node topic-apply.js --from-supabase [--env test --suggestion-id ID --topics PATH]`);
    process.exit(2);
  }
  const topicsPath = argValue('--topics') ? path.resolve(argValue('--topics')) : topicsMod.CONFIG_PATH;
  const dryRun = process.argv.includes('--dry-run');
  if (!dryRun) ensureFlock(lockPathFor(topicsPath));

  const op = { kind, force: process.argv.includes('--force') };
  if (kind === 'add') op.draft = readJsonArg('--draft');
  else {
    op.topic = argValue('--topic');
    if (!op.topic) throw new ApplyError('--topic ID is required', 'usage');
    if (kind === 'edit') op.patch = readJsonArg('--patch');
  }
  const opId = argValue('--op-id') || `manual-${new Date().toISOString().replace(/[-:.]/g, '').slice(0, 15)}`;
  const by = argValue('--by') || process.env.USER || 'claude-code';
  const result = applyToFile({ topicsPath, op, opId, by, dryRun });
  const { doc, ...rest } = result;
  console.log(JSON.stringify(rest, null, 2));
  if (dryRun && doc) console.error(`[dry run] would write ${topicsPath}; prompt and searches render.`);
}

async function main() {
  if (process.argv.includes('--from-supabase')) {
    // The weekly apply of accepted topic suggestions (topic-apply-supabase.js).
    const worker = require('./topic-apply-supabase');
    const topicsPath = argValue('--topics') ? path.resolve(argValue('--topics')) : topicsMod.CONFIG_PATH;
    ensureFlock(lockPathFor(topicsPath));
    const code = await worker.main({ argv: process.argv, topicsPath });
    process.exit(code);
  }
  manualMain();
}

module.exports = { KINDS, ApplyError, applyOperation, applyToFile, historyHasOp, slugify, lockPathFor };

if (require.main === module) {
  main().catch(err => {
    console.error(err instanceof ApplyError ? `${err.code}: ${err.message}` : err);
    process.exit(1);
  });
}
