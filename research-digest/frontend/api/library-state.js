// Vercel Serverless Function: GET /api/library-state
// Admin-only snapshot of every saved-library row's identifiers and vault
// state, so the digest and library pages can render "Queued / In vault"
// badges. Reads `papers` with the service key. The same vault state is public:
// the `public_papers` view has it, and the home page shows it to everyone.

'use strict';

const { requireAdmin } = require('./_lib/auth');
const { isConfigured, supabaseRequest, getConfig } = require('./_lib/supabase');
const { digestSlug } = require('./_lib/library');

const PAGE_SIZE = 1000;
const MAX_PAGES = 20;
const FIELDS = 'paper_id,pmid,doi,synced_to_vault,vault_imported';

module.exports = async (req, res) => {
  res.setHeader('Cache-Control', 'no-store');
  if (req.method !== 'GET') return res.status(405).json({ error: 'Method not allowed' });

  const expected = process.env.DIGEST_ADMIN_PASSWORD;
  if (!expected) return res.status(500).json({ error: 'Not configured' });
  if (!requireAdmin(req, expected)) {
    return res.status(401).json({ error: 'Unauthorized' });
  }

  if (!isConfigured()) return res.status(500).json({ error: 'Database not configured' });

  try {
    const { url } = getConfig();
    const target = new URL(`${url}/rest/v1/papers?select=${FIELDS}&order=paper_id.asc`);
    const rows = [];

    for (let page = 0; page < MAX_PAGES; page++) {
      const from = page * PAGE_SIZE;
      const resp = await supabaseRequest('GET', target, {
        headers: { 'Range-Unit': 'items', Range: `${from}-${from + PAGE_SIZE - 1}` },
      });
      if (resp.status === 416) break;
      if (resp.status >= 300) {
        console.error('library-state: fetch failed', resp.status, resp.body);
        return res.status(502).json({ error: 'Failed to read library', detail: resp.body });
      }
      const batch = JSON.parse(resp.body || '[]');
      for (const r of batch) {
        rows.push({
          paper_id: r.paper_id,
          pmid: r.pmid || null,
          doi: r.doi || null,
          digest_paper_id: digestSlug(r),
          synced_to_vault: Boolean(r.synced_to_vault),
          vault_imported: Boolean(r.vault_imported),
        });
      }
      if (batch.length < PAGE_SIZE) break;
    }

    return res.status(200).json({ rows, total: rows.length });
  } catch (err) {
    console.error('library-state: error', err.message);
    return res.status(502).json({ error: 'Internal error', detail: err.message });
  }
};
