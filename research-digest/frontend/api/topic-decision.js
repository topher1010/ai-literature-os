// Vercel Serverless Function: POST /api/topic-decision
// Records the admin's decision on an interest-drift suggestion (Living Interests
// Phase 4). Body: { id, action, draft_hash }. State machine:
//
//   pending --Add / Fade-----------> accepted  (decided_at)
//   pending --Not now (add)--------> snoozed   (decided_at, snooze_until = now + 90 days)
//   pending --Keep (fade)----------> snoozed   (decided_at, snooze_until = now + 180 days)
//   pending --Never / Never ask----> never     (decided_at)
//   pending --(60 days, monthly job)-> expired
//   accepted --(weekly apply)------> applied / failed / stale
//
// One conditional PostgREST PATCH:
//   id=eq.<id>&env=eq.<TOPIC_SUGGESTIONS_ENV>&status=eq.pending&draft_hash=eq.<hash>[&kind=eq.<kind>]
// with Prefer: return=representation. Zero rows updated: re-read the row; if it
// already has the requested status return 200 with it (idempotent repeat,
// timestamps untouched); otherwise 409 with the authoritative row. No merge
// upsert, so a stale tab can never move `applied` back to `accepted` or
// `never` to anything.

'use strict';

const { requireAdmin } = require('./_lib/auth');
const { isConfigured, supabaseRequest, getConfig, eqFilter } = require('./_lib/supabase');

const DAY = 86400000;
const ACTIONS = {
  add: { kind: 'add', status: 'accepted' },
  fade: { kind: 'fade', status: 'accepted' },
  'not-now': { kind: 'add', status: 'snoozed', snoozeDays: 90 },
  keep: { kind: 'fade', status: 'snoozed', snoozeDays: 180 },
  never: { kind: null, status: 'never' },
};

function suggestionsEnv() {
  return process.env.TOPIC_SUGGESTIONS_ENV || 'production';
}

// Pure: the PATCH body for an action at time `now`.
function transition(action, now = new Date()) {
  const t = ACTIONS[action];
  if (!t) return null;
  const body = { status: t.status, decided_at: now.toISOString() };
  if (t.snoozeDays) body.snooze_until = new Date(now.getTime() + t.snoozeDays * DAY).toISOString();
  return { ...t, body };
}

module.exports = async (req, res) => {
  res.setHeader('Cache-Control', 'no-store');
  if (req.method !== 'POST') return res.status(405).json({ error: 'Method not allowed' });

  const expected = process.env.DIGEST_ADMIN_PASSWORD;
  if (!expected) return res.status(500).json({ error: 'Not configured' });
  if (!requireAdmin(req, expected)) return res.status(401).json({ error: 'Unauthorized' });

  const { id, action, draft_hash: draftHash } = req.body || {};
  if (typeof id !== 'string' || !/^[0-9a-f-]{36}$/i.test(id)) return res.status(400).json({ error: 'id required' });
  if (typeof draftHash !== 'string' || !/^[0-9a-f]{64}$/i.test(draftHash)) return res.status(400).json({ error: 'draft_hash required' });
  const t = transition(action);
  if (!t) return res.status(400).json({ error: 'action must be one of ' + Object.keys(ACTIONS).join(', ') });

  if (!isConfigured()) return res.status(500).json({ error: 'Database not configured' });

  try {
    const { url } = getConfig();
    const env = suggestionsEnv();
    const filters = [eqFilter('id', id), eqFilter('env', env), 'status=eq.pending', eqFilter('draft_hash', draftHash)];
    if (t.kind) filters.push(eqFilter('kind', t.kind));
    const patch = await supabaseRequest('PATCH', new URL(`${url}/rest/v1/topic_suggestions?${filters.join('&')}`), {
      body: JSON.stringify(t.body),
      headers: { Prefer: 'return=representation' },
    });
    if (patch.status >= 300) {
      return res.status(502).json({ error: 'Database write failed', detail: patch.body });
    }
    const updated = JSON.parse(patch.body || '[]');
    if (updated.length === 1) return res.status(200).json({ ok: true, row: updated[0] });

    // Zero rows: re-read the authoritative row.
    const read = await supabaseRequest('GET', new URL(`${url}/rest/v1/topic_suggestions?select=*&${eqFilter('id', id)}&${eqFilter('env', env)}`));
    if (read.status >= 300) return res.status(502).json({ error: 'Database read failed', detail: read.body });
    const rows = JSON.parse(read.body || '[]');
    if (!rows.length) return res.status(404).json({ error: 'Suggestion not found' });
    const row = rows[0];
    if (row.status === t.status && row.draft_hash === draftHash) {
      return res.status(200).json({ ok: true, row, repeated: true });
    }
    return res.status(409).json({ error: 'Suggestion already decided or changed', row });
  } catch (err) {
    console.error('topic-decision: error', err.message);
    return res.status(502).json({ error: 'Internal error', detail: err.message });
  }
};

module.exports.transition = transition;
module.exports.ACTIONS = ACTIONS;
