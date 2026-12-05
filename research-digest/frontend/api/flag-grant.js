// Vercel Serverless Function: POST /api/flag-grant
// Toggles a "flag this grant for follow-up" mark in public.flagged_grants.
// Body: { grantId: string, flagged: boolean }
//   flagged=true  → upsert (merge-duplicates so re-flagging is a no-op)
//   flagged=false → delete the row
// Admin auth required.

'use strict';

const { requireAdmin } = require('./_lib/auth');
const { isConfigured, supabaseRequest, eqFilter, getConfig } = require('./_lib/supabase');

module.exports = async (req, res) => {
  if (req.method !== 'POST') return res.status(405).json({ error: 'Method not allowed' });

  const expected = process.env.DIGEST_ADMIN_PASSWORD;
  if (!expected) return res.status(500).json({ error: 'Not configured' });
  if (!requireAdmin(req, expected)) {
    return res.status(401).json({ error: 'Unauthorized' });
  }

  const { grantId, flagged } = req.body || {};
  if (typeof grantId !== 'string' || !grantId.trim()) {
    return res.status(400).json({ error: 'grantId required' });
  }
  if (typeof flagged !== 'boolean') {
    return res.status(400).json({ error: 'flagged must be boolean' });
  }

  if (!isConfigured()) return res.status(500).json({ error: 'Database not configured' });

  try {
    const { url } = getConfig();
    const id = grantId.trim();

    if (flagged) {
      const target = new URL(`${url}/rest/v1/flagged_grants`);
      const result = await supabaseRequest('POST', target, {
        body: JSON.stringify({ grant_id: id }),
        headers: {
          Prefer: 'resolution=merge-duplicates,return=minimal',
        },
      });
      if (result.status >= 300) {
        return res.status(502).json({ error: 'Database write failed', detail: result.body });
      }
    } else {
      const filter = eqFilter('grant_id', id);
      const target = new URL(`${url}/rest/v1/flagged_grants?${filter}`);
      const result = await supabaseRequest('DELETE', target, {
        headers: { Prefer: 'return=minimal' },
      });
      if (result.status >= 300) {
        return res.status(502).json({ error: 'Database delete failed', detail: result.body });
      }
    }

    return res.status(200).json({ ok: true, grantId: id, flagged });
  } catch (err) {
    return res.status(502).json({ error: err.message });
  }
};
