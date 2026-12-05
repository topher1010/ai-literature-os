#!/usr/bin/env node
/**
 * backfill-grant-types.js — one-time correction of digest_grants.is_new.
 *
 * Older versions of the pipeline took is_new from RePORTER's own is_new flag,
 * which is true for any award notice in the fiscal year, so year-N
 * continuations showed as "New" on the site. New rows derive is_new from the
 * NIH application type (poll-grants.js isNewAward). digest_grants does not
 * store project_num, so this script looks each core project number up in
 * RePORTER (`project_nums: ["<core>*"]`, the only wildcard form the API
 * honors), takes the record for the stored fiscal year (or the latest), and
 * PATCHes is_new where it differs. Nothing else on the row changes.
 *
 *   node scripts/backfill-grant-types.js --dry-run
 *   node scripts/backfill-grant-types.js
 *
 * Needs SUPABASE_URL and SUPABASE_SERVICE_KEY. Save the table first (the dry
 * run prints every change it would make).
 */

'use strict';

const { isNewAward, applTypeFromProjectNum } = require('./poll-grants');

const SUPABASE_URL = process.env.SUPABASE_URL;
const KEY = process.env.SUPABASE_SERVICE_KEY;
const DRY = process.argv.includes('--dry-run');
if (!SUPABASE_URL || !KEY) { console.error('SUPABASE_URL / SUPABASE_SERVICE_KEY not set'); process.exit(1); }
const headers = { apikey: KEY, Authorization: `Bearer ${KEY}`, 'Content-Type': 'application/json' };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

async function reporterLookup(core) {
  const body = { criteria: { project_nums: [`${core}*`] }, offset: 0, limit: 50 };
  const res = await fetch('https://api.reporter.nih.gov/v2/projects/search', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`RePORTER ${res.status}`);
  const j = await res.json();
  return (j.results || []).map(r => ({ pn: r.project_num, core: r.core_project_num, fy: r.fiscal_year }));
}

// PostgREST returns at most 1,000 rows per request: page with Range headers.
async function fetchAllGrants() {
  const rows = [];
  for (let from = 0; ; from += 1000) {
    const res = await fetch(`${SUPABASE_URL}/rest/v1/digest_grants?select=id,grant_id,is_new,fiscal_year,title&order=id`,
      { headers: { ...headers, Range: `${from}-${from + 999}` } });
    if (!res.ok) throw new Error(`GET ${res.status}`);
    const page = await res.json();
    rows.push(...page);
    if (page.length < 1000) return rows;
  }
}

(async () => {
  const rows = await fetchAllGrants();
  console.log(`Loaded ${rows.length} digest_grants rows`);

  const changes = [];
  const unresolved = [];
  const typeCounts = {};
  for (const g of rows) {
    let recs;
    try { recs = await reporterLookup(g.grant_id); } catch (e) { unresolved.push({ ...g, why: e.message }); continue; }
    await sleep(300);
    const mine = recs.filter(r => r.core === g.grant_id);
    if (!mine.length) { unresolved.push({ ...g, why: 'no RePORTER match' }); continue; }
    const pick = mine.find(r => r.fy === g.fiscal_year) || mine.sort((a, b) => (b.fy || 0) - (a.fy || 0))[0];
    const t = applTypeFromProjectNum(pick.pn);
    typeCounts[t || '?'] = (typeCounts[t || '?'] || 0) + 1;
    const shouldBeNew = isNewAward(pick.pn);
    if (shouldBeNew !== Boolean(g.is_new)) changes.push({ id: g.id, grant_id: g.grant_id, from: Boolean(g.is_new), to: shouldBeNew, pn: pick.pn, fy: pick.fy });
  }

  console.log(`Application types seen: ${JSON.stringify(typeCounts)}`);
  console.log(`Rows to change: ${changes.length}; unresolved: ${unresolved.length}`);
  for (const c of changes.slice(0, 8)) console.log(`  ${c.grant_id}: ${c.from} -> ${c.to} (${c.pn}, FY${c.fy})`);
  for (const u of unresolved.slice(0, 8)) console.log(`  UNRESOLVED ${u.grant_id}: ${u.why}`);
  if (DRY) { console.log('[DRY RUN] No writes.'); return; }

  let done = 0;
  for (const c of changes) {
    const r = await fetch(`${SUPABASE_URL}/rest/v1/digest_grants?id=eq.${c.id}`, {
      method: 'PATCH', headers: { ...headers, Prefer: 'return=representation' }, body: JSON.stringify({ is_new: c.to }),
    });
    if (!r.ok) throw new Error(`PATCH ${c.id} ${r.status}: ${await r.text()}`);
    const back = await r.json();
    if (back.length !== 1) throw new Error(`PATCH ${c.id} updated ${back.length} rows`);
    done += 1;
  }
  console.log(`Patched ${done} rows.`);
})().catch(e => { console.error(e); process.exit(1); });
