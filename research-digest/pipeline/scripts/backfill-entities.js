#!/usr/bin/env node
/**
 * backfill-entities.js — one-time decode of HTML entities already stored in
 * digest_papers (title, authors, journal, abstract). PubMed XML carries
 * numeric and named character references (`Salm&#xf3;n`, `&amp;`); the site
 * escapes everything it renders, so undecoded entities display literally.
 * New rows are decoded at ingest (poll-journals.js + text-utils.js); run this
 * once to repair rows written by an older version of the pipeline.
 *
 * Only the four text columns are PATCHed, by integer id, and only when the
 * decoded value differs. Nothing else on the row is touched. Reads page with
 * Range headers (PostgREST returns at most 1,000 rows per request).
 *
 *   node scripts/backfill-entities.js --dry-run   # report counts + samples
 *   node scripts/backfill-entities.js             # apply
 *
 * Both modes write the BEFORE values of every row that would change to
 * --backup <file> (default backups/digest_papers-entities-before-<date>.json
 * in this pipeline folder) so the change is reversible.
 *
 * Needs SUPABASE_URL and SUPABASE_SERVICE_KEY.
 */

'use strict';

const { decodeEntities, decodeDeep } = require('./text-utils');

const SUPABASE_URL = process.env.SUPABASE_URL;
const KEY = process.env.SUPABASE_SERVICE_KEY;
const DRY = process.argv.includes('--dry-run');
const fs = require('fs');
const path = require('path');
const bi = process.argv.indexOf('--backup');
const BACKUP = bi !== -1 ? process.argv[bi + 1]
  : path.join(__dirname, '..', 'backups', `digest_papers-entities-before-${new Date().toISOString().slice(0, 10)}.json`);
const ENTITY = /&(#x?[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);/;

if (!SUPABASE_URL || !KEY) {
  console.error('SUPABASE_URL / SUPABASE_SERVICE_KEY not set');
  process.exit(1);
}

const headers = { apikey: KEY, Authorization: `Bearer ${KEY}`, 'Content-Type': 'application/json' };

async function fetchAll() {
  const rows = [];
  const page = 1000;
  for (let from = 0; ; from += page) {
    const res = await fetch(`${SUPABASE_URL}/rest/v1/digest_papers?select=id,paper_id,title,authors,journal,abstract&order=id`,
      { headers: { ...headers, Range: `${from}-${from + page - 1}`, Prefer: 'count=exact' } });
    if (!res.ok && res.status !== 206) throw new Error(`GET ${res.status}: ${await res.text()}`);
    const chunk = await res.json();
    rows.push(...chunk);
    const cr = res.headers.get('content-range') || '';
    const total = parseInt(cr.split('/')[1], 10);
    if (!chunk.length || !Number.isFinite(total) || rows.length >= total) break;
  }
  return rows;
}

function hasEntity(v) {
  if (Array.isArray(v)) return v.some(hasEntity);
  return typeof v === 'string' && ENTITY.test(v);
}

async function patch(id, data) {
  const res = await fetch(`${SUPABASE_URL}/rest/v1/digest_papers?id=eq.${id}`, {
    method: 'PATCH', headers: { ...headers, Prefer: 'return=representation' }, body: JSON.stringify(data),
  });
  if (!res.ok) throw new Error(`PATCH ${id} ${res.status}: ${await res.text()}`);
  const back = await res.json();
  if (!Array.isArray(back) || back.length !== 1) throw new Error(`PATCH ${id} updated ${Array.isArray(back) ? back.length : '?'} rows`);
}

(async () => {
  const rows = await fetchAll();
  console.log(`Loaded ${rows.length} digest_papers rows`);
  const changes = [];
  const perField = { title: 0, authors: 0, journal: 0, abstract: 0 };
  for (const r of rows) {
    const data = {};
    for (const f of ['title', 'journal', 'abstract']) {
      if (hasEntity(r[f])) {
        const d = decodeEntities(r[f]);
        if (d !== r[f]) { data[f] = d; perField[f] += 1; }
      }
    }
    if (hasEntity(r.authors)) {
      const d = decodeDeep(r.authors);
      if (JSON.stringify(d) !== JSON.stringify(r.authors)) { data.authors = d; perField.authors += 1; }
    }
    if (Object.keys(data).length) changes.push({ id: r.id, paper_id: r.paper_id, data });
  }
  console.log(`Rows needing a decode: ${changes.length}`);
  console.log(`Per field: ${JSON.stringify(perField)}`);
  for (const c of changes.slice(0, 5)) {
    const f = Object.keys(c.data)[0];
    const before = rows.find(r => r.id === c.id)[f];
    console.log(`  [${c.paper_id}] ${f}: ${JSON.stringify(before).slice(0, 90)} -> ${JSON.stringify(c.data[f]).slice(0, 90)}`);
  }
  // Safety: refuse to write anything that still looks like it has markup.
  const suspicious = changes.filter(c => Object.values(c.data).some(v => /<[a-z][^>]*>/i.test(Array.isArray(v) ? v.join(' ') : v)));
  if (suspicious.length) {
    console.error(`Refusing: ${suspicious.length} decoded values contain tags, e.g. ${suspicious[0].paper_id}`);
    process.exit(2);
  }
  const before = changes.map(c => { const r = rows.find(x => x.id === c.id); return { id: r.id, paper_id: r.paper_id, title: r.title, authors: r.authors, journal: r.journal, abstract: r.abstract }; });
  fs.mkdirSync(path.dirname(BACKUP), { recursive: true });
  fs.writeFileSync(BACKUP, JSON.stringify(before, null, 1));
  console.log(`Backup of before-values: ${BACKUP} (${before.length} rows)`);
  if (DRY) { console.log('[DRY RUN] No writes.'); return; }
  let done = 0;
  for (const c of changes) {
    await patch(c.id, c.data);
    done += 1;
    if (done % 100 === 0) console.log(`  patched ${done}/${changes.length}`);
  }
  console.log(`Patched ${done} rows.`);
})().catch(e => { console.error(e); process.exit(1); });
