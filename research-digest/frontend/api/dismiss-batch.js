// Vercel Serverless Function: POST /api/dismiss-batch
// Records a "Done reviewing" dismissal for one weekly batch in Supabase
// (public.dismissed_batches). Admin auth required. Idempotent — re-dismissing
// the same batch is a no-op via PostgREST's merge-duplicates resolution.

'use strict';

const { requireAdmin } = require('./_lib/auth');
const { isConfigured, supabaseRequest, getConfig } = require('./_lib/supabase');

module.exports = async (req, res) => {
  if (req.method !== 'POST') return res.status(405).json({ error: 'Method not allowed' });

  const expected = process.env.DIGEST_ADMIN_PASSWORD;
  if (!expected) return res.status(500).json({ error: 'Not configured' });
  if (!requireAdmin(req, expected)) {
    return res.status(401).json({ error: 'Unauthorized' });
  }

  const { batch } = req.body || {};
  if (typeof batch !== 'string' || !batch.trim()) {
    return res.status(400).json({ error: 'batch required' });
  }

  if (!isConfigured()) return res.status(500).json({ error: 'Database not configured' });

  try {
    const { url } = getConfig();
    const target = new URL(`${url}/rest/v1/dismissed_batches`);
    const result = await supabaseRequest('POST', target, {
      body: JSON.stringify({ batch: batch.trim() }),
      headers: {
        Prefer: 'resolution=merge-duplicates,return=minimal',
      },
    });
    if (result.status >= 300) {
      return res.status(502).json({ error: 'Database write failed', detail: result.body });
    }
    return res.status(200).json({ ok: true, batch: batch.trim() });
  } catch (err) {
    return res.status(502).json({ error: err.message });
  }
};
