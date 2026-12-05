// Vercel Serverless Function: GET /api/topic-suggestions
// Admin-only read of pending interest-drift suggestions for the digest-page
// card (Living Interests Phase 4). Modelled on library-state.js: requireAdmin
// (the HMAC `digest-auth` cookie, not the JS-visible `digest-admin` one), the
// service key on the server, Cache-Control: no-store. Returns at most 2 rows
// with status = pending and env = TOPIC_SUGGESTIONS_ENV (server-side, default
// production), adds before fades, newest first. The browser never reads
// topic_suggestions through the anonymous client and nothing about
// suggestions is embedded in static assets. Rendering escapes every string
// (lib/topic-card.js).

'use strict';

const { requireAdmin } = require('./_lib/auth');
const { isConfigured, supabaseRequest, getConfig } = require('./_lib/supabase');

const FIELDS = 'id,kind,topic_id,theme_key,draft,draft_hash,trigger_pmids,evidence,status,created_at';
const LIMIT = 2;

function suggestionsEnv() {
  return process.env.TOPIC_SUGGESTIONS_ENV || 'production';
}

module.exports = async (req, res) => {
  res.setHeader('Cache-Control', 'no-store');
  if (req.method !== 'GET') return res.status(405).json({ error: 'Method not allowed' });

  const expected = process.env.DIGEST_ADMIN_PASSWORD;
  if (!expected) return res.status(500).json({ error: 'Not configured' });
  if (!requireAdmin(req, expected)) return res.status(401).json({ error: 'Unauthorized' });
  if (!isConfigured()) return res.status(500).json({ error: 'Database not configured' });

  try {
    const { url } = getConfig();
    const env = suggestionsEnv();
    const target = new URL(`${url}/rest/v1/topic_suggestions?select=${FIELDS}&env=eq.${encodeURIComponent(env)}&status=eq.pending&order=kind.asc,created_at.desc&limit=${LIMIT}`);
    const resp = await supabaseRequest('GET', target);
    if (resp.status >= 300) {
      console.error('topic-suggestions: fetch failed', resp.status, resp.body);
      return res.status(502).json({ error: 'Failed to read suggestions', detail: resp.body });
    }
    const rows = JSON.parse(resp.body || '[]').map((r) => ({
      id: r.id,
      kind: r.kind,
      topic_id: r.topic_id || null,
      theme_key: r.theme_key || null,
      draft: r.draft || null,
      draft_hash: r.draft_hash,
      trigger_pmids: Array.isArray(r.trigger_pmids) ? r.trigger_pmids : [],
      evidence: r.evidence || {},
      status: r.status,
      created_at: r.created_at,
    }));
    return res.status(200).json({ env, rows });
  } catch (err) {
    console.error('topic-suggestions: error', err.message);
    return res.status(502).json({ error: 'Internal error', detail: err.message });
  }
};

module.exports.suggestionsEnv = suggestionsEnv;
