// Vercel Serverless Function: POST /api/save
// One-click "Save to vault": copies a digest row into the saved library (if
// absent) and queues it for vault import (synced_to_vault = true). Admin only.
//
// Body: { paper_id (digest slug), op_id (client UUID), ui: { cutoff, expander_open } }
// Response: { library_id, state } with state in queued | imported.
//
// Invariants (see frontend/README.md, "Saving a paper"):
//   - Existing rows get PATCH { synced_to_vault: true } and nothing else.
//   - vault_imported is never written except as `false` on a brand-new row.
//   - Uniqueness is enforced by the DB (paper_id, papers_pmid_idx,
//     papers_doi_lower_idx); an insert conflict re-resolves instead of retrying.
//   - A save_events insert failure never changes the response.

'use strict';

const { requireAdmin } = require('./_lib/auth');
const {
  isConfigured,
  supabaseRequest,
  eqFilter,
  quoteId,
  orFilter,
  ilikeFilter,
  likeLiteral,
  getConfig,
} = require('./_lib/supabase');
const { normalizeDoi, libraryState, getISOWeek } = require('./_lib/library');

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DIGEST_FIELDS = [
  'paper_id', 'pmid', 'doi', 'title', 'authors', 'journal', 'pub_date', 'abstract',
  'ai_summary', 'why_it_matters', 'full_summary',
  'sonnet_relevance', 'sonnet_surprise', 'sonnet_combined', 'batch',
].join(',');
const LIBRARY_FIELDS = 'paper_id,pmid,doi,synced_to_vault,vault_imported';

module.exports = async (req, res) => {
  if (req.method !== 'POST') return res.status(405).json({ error: 'Method not allowed' });

  const expected = process.env.DIGEST_ADMIN_PASSWORD;
  if (!expected) return res.status(500).json({ error: 'Not configured' });
  if (!requireAdmin(req, expected)) {
    return res.status(401).json({ error: 'Unauthorized' });
  }

  const { paper_id: slugRaw, op_id: opId, ui } = req.body || {};
  if (typeof slugRaw !== 'string' || !slugRaw.trim()) {
    return res.status(400).json({ error: 'paper_id required' });
  }
  if (typeof opId !== 'string' || !UUID_RE.test(opId)) {
    return res.status(400).json({ error: 'op_id must be a UUID' });
  }
  const slug = slugRaw.trim();
  const cutoff = ui && typeof ui.cutoff === 'number' && Number.isFinite(ui.cutoff) ? ui.cutoff : null;
  const expanderOpen = ui && typeof ui.expander_open === 'boolean' ? ui.expander_open : null;

  if (!isConfigured()) return res.status(500).json({ error: 'Database not configured' });

  try {
    const { url } = getConfig();
    const base = `${url}/rest/v1`;

    // 1. Digest row (source of truth for metadata and batch).
    const digestResp = await supabaseRequest(
      'GET',
      new URL(`${base}/digest_papers?select=${DIGEST_FIELDS}&${eqFilter('paper_id', slug)}&limit=1`)
    );
    if (digestResp.status >= 300) {
      console.error('save: digest lookup failed', digestResp.status, digestResp.body);
      return res.status(502).json({ error: 'Failed to look up paper' });
    }
    const digest = JSON.parse(digestResp.body || '[]')[0];
    if (!digest) return res.status(404).json({ error: 'Unknown paper_id' });

    const batch = digest.batch || null;
    const pmid = digest.pmid ? String(digest.pmid) : null;
    const rawDoi = digest.doi ? String(digest.doi).trim() : null;
    const ndoi = normalizeDoi(rawDoi);
    // Stored form: resolver prefix stripped, case preserved (matches what the
    // pipeline stores and what the lower(doi) unique index compares).
    const storedDoi = rawDoi ? rawDoi.replace(/^https?:\/\/(dx\.)?doi\.org\//i, '').replace(/^doi:\s*/i, '').trim() || null : null;

    // 2. Resolve an existing library row: slug, then PMID, then normalized DOI.
    //    Two cheap queries (or=() for exact ids; a top-level ilike for the
    //    case-insensitive DOI) merged in JS, where equality is decided after
    //    normalization so the DB-side filters only narrow candidates.
    async function resolve() {
      const exact = [`paper_id.eq.${quoteId(slug)}`];
      if (pmid) exact.push(`pmid.eq.${quoteId(pmid)}`, `paper_id.eq.${quoteId(pmid)}`);
      if (ndoi) {
        // Legacy rows keyed by raw DOI may have doi = NULL; match the id
        // column too, in both raw and normalized forms.
        const forms = [...new Set([rawDoi, ndoi].filter(Boolean))];
        for (const f of forms) exact.push(`paper_id.eq.${quoteId(f)}`, `doi.eq.${quoteId(f)}`);
      }
      const requests = [
        supabaseRequest('GET', new URL(`${base}/papers?select=${LIBRARY_FIELDS}&${orFilter(exact)}`)),
      ];
      // Case-insensitive DOI lookup. `*` is PostgREST's LIKE wildcard with no
      // escape, so a DOI containing one falls back to the exact clauses above.
      if (ndoi && !ndoi.includes('*')) {
        requests.push(
          supabaseRequest(
            'GET',
            new URL(`${base}/papers?select=${LIBRARY_FIELDS}&${ilikeFilter('doi', '*' + likeLiteral(ndoi))}`)
          )
        );
      }
      const responses = await Promise.all(requests);
      const rows = [];
      const seen = new Set();
      for (const r of responses) {
        if (r.status >= 300) throw new Error(`library lookup failed: ${r.status} ${r.body}`);
        for (const row of JSON.parse(r.body || '[]')) {
          if (!seen.has(row.paper_id)) {
            seen.add(row.paper_id);
            rows.push(row);
          }
        }
      }
      const bySlug = rows.filter((r) => r.paper_id === slug);
      const byPmid = pmid ? rows.filter((r) => r.pmid === pmid || r.paper_id === pmid) : [];
      const byDoi = ndoi
        ? rows.filter((r) => normalizeDoi(r.doi) === ndoi || normalizeDoi(r.paper_id) === ndoi)
        : [];
      const ids = [...new Set([...bySlug, ...byPmid, ...byDoi].map((r) => r.paper_id))];
      if (ids.length > 1) return { ambiguous: true, candidates: ids };
      return { row: ids.length ? rows.find((r) => r.paper_id === ids[0]) : null };
    }

    let resolved = await resolve();
    if (resolved.ambiguous) {
      return res.status(409).json({ error: 'Ambiguous library match', candidates: resolved.candidates });
    }

    let row = resolved.row;
    let newlySaved = false;

    // 3. Absent: plain insert (no merge). The DB decides uniqueness.
    if (!row) {
      const now = new Date();
      const insertBody = {
        paper_id: pmid || storedDoi || slug,
        pmid: pmid,
        doi: storedDoi,
        title: digest.title || 'Unknown',
        authors: Array.isArray(digest.authors) ? digest.authors.join(', ') : digest.authors || null,
        journal: digest.journal || null,
        pub_date: digest.pub_date || null,
        abstract: digest.abstract || null,
        ai_summary: digest.ai_summary || null,
        why_it_matters: digest.why_it_matters || null,
        relevance_score: digest.sonnet_relevance ?? null,
        surprise_score: digest.sonnet_surprise ?? null,
        combined_score: digest.sonnet_combined ?? null,
        status: 'selected',
        selected_date: now.toISOString(),
        batch_week: getISOWeek(now),
        full_summary: digest.full_summary || null,
        synced_to_vault: true,
        vault_imported: false,
      };
      const insertResp = await supabaseRequest('POST', new URL(`${base}/papers`), {
        body: JSON.stringify(insertBody),
        headers: { Prefer: 'return=representation' },
      });

      if (insertResp.status === 409) {
        // Lost a race (or matched a legacy row the filters missed). Re-resolve once.
        resolved = await resolve();
        if (resolved.ambiguous) {
          return res.status(409).json({ error: 'Ambiguous library match', candidates: resolved.candidates });
        }
        if (!resolved.row) {
          console.error('save: insert conflict but no row resolved', insertResp.body);
          return res.status(502).json({ error: 'Insert conflict could not be resolved' });
        }
        row = resolved.row;
      } else if (insertResp.status >= 300) {
        console.error('save: insert failed', insertResp.status, insertResp.body);
        return res.status(502).json({ error: 'Database write failed', detail: insertResp.body });
      } else {
        row = JSON.parse(insertResp.body || '[]')[0] || { ...insertBody };
        newlySaved = true;
      }
    }

    // 4. Present: queue it. Only synced_to_vault is ever written here.
    if (!newlySaved) {
      const patchResp = await supabaseRequest(
        'PATCH',
        new URL(`${base}/papers?${eqFilter('paper_id', row.paper_id)}`),
        {
          body: JSON.stringify({ synced_to_vault: true }),
          headers: { Prefer: 'return=representation' },
        }
      );
      if (patchResp.status >= 300) {
        console.error('save: patch failed', patchResp.status, patchResp.body);
        return res.status(502).json({ error: 'Database update failed', detail: patchResp.body });
      }
      const updated = JSON.parse(patchResp.body || '[]')[0];
      row = updated || { ...row, synced_to_vault: true };
    }

    const libraryId = row.paper_id;

    // 5. Save event. op_id is unique, so a retry collapses to one row.
    //    Any failure is logged and ignored; it never alters the response.
    const event = await supabaseRequest('POST', new URL(`${base}/save_events`), {
      body: JSON.stringify({
        op_id: opId,
        paper_id: slug,
        library_id: libraryId,
        batch,
        cutoff,
        expander_open: expanderOpen,
        newly_saved: newlySaved,
      }),
      headers: { Prefer: 'return=minimal' },
    }).catch((err) => ({ status: 0, body: err.message }));
    if (event.status >= 300 && event.status !== 409) {
      console.error('save: event insert failed', event.status, event.body);
    }

    // 6. Response.
    return res.status(200).json({ library_id: libraryId, state: libraryState(row) });
  } catch (err) {
    console.error('save: error', err.message, err.stack);
    return res.status(502).json({ error: 'Internal error', detail: err.message });
  }
};
