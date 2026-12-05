#!/usr/bin/env node
/**
 * digest-stats.js — read-only statistics for the research digest.
 *
 * Joins saved library rows (papers) to digest rows (digest_papers) and reports
 * save rate by Sonnet relevance bin and by search source, a display-threshold
 * what-if, AUC per score on a common cohort, unmatched identities, below-3.0
 * and missing-score rows, recent batches, save events, and vault outcomes
 * (import flag, full text, integration) from local frontmatter.
 *
 * --misses audits vault papers that entered PubMed in the last DAYS days (and
 * after the digest began): shown at >= 4.5, stored below the display cutoff,
 * fetched but scored below 3.0, or never fetched. Never-fetched papers are run
 * against the current searches, which separates an intake bug (a search
 * matches) from a topic the searches do not cover (none matches).
 *
 * Never writes: Supabase access is GET only, the vault is only read.
 *
 * Usage:
 *   node digest-stats.js                       # live Supabase (service key from env)
 *   node digest-stats.js --snapshot DIR        # frozen snapshot (dp*.json, saved.json, dismissed.json)
 *   node digest-stats.js --json                # machine-readable output
 *   node digest-stats.js --vault DIR | --no-vault   (default $VAULT_DIR)
 *   node digest-stats.js --batches 8           # recent batches to tabulate
 *   node digest-stats.js --misses [DAYS]       # miss audit, default 180 days (PubMed calls)
 *
 * Snapshot mode: save the tables once (digest_papers as dp1.json, dp2.json,
 * ... in 1,000-row pages, papers as saved.json, dismissed_batches as
 * dismissed.json) before you change thresholds or prompts, and re-run against
 * it later to confirm the numbers reproduce. Live reads page with Range
 * headers because PostgREST returns at most 1,000 rows per request.
 */

'use strict';

const https = require('https');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const { URL } = require('url');

const DEFAULT_VAULT = process.env.VAULT_DIR ? path.resolve(process.env.VAULT_DIR) : null;
const THRESHOLDS = [3.0, 4.0, 4.5, 5.0, 6.0];
const BINS = [
  { label: '<3.0', lo: -Infinity, hi: 3 },
  { label: '3.x', lo: 3, hi: 4 },
  { label: '4.x', lo: 4, hi: 5 },
  { label: '5.x', lo: 5, hi: 6 },
  { label: '6.x', lo: 6, hi: 7 },
  { label: '7+', lo: 7, hi: Infinity },
];
const AUC_SIGNALS = {
  relevance: r => r.sonnet_relevance,
  combined: r => r.sonnet_combined,
  surprise: r => r.sonnet_surprise,
  embedding_core: r => r.embedding_core,
  embedding_weighted: r => r.embedding_combined,
  embedding_max: r => Math.max(r.embedding_core, r.embedding_methods, r.embedding_adjacent),
};
const COHORT_COLUMNS = ['sonnet_relevance', 'sonnet_surprise', 'sonnet_combined',
  'embedding_core', 'embedding_methods', 'embedding_adjacent', 'embedding_combined'];

// ── Identity ──────────────────────────────────────────────────────────────────

function normalizeDoi(s) {
  if (!s) return null;
  const d = String(s).trim().toLowerCase()
    .replace(/^https?:\/\/(dx\.)?doi\.org\//, '')
    .replace(/^doi:\s*/, '');
  return d.startsWith('10.') ? d : null;
}

// Digest paper_id for a DOI paper, as poll-journals.js makePaperEntry builds it.
function doiSlug(doi) {
  return doi ? doi.replace(/\//g, '_').replace(/\./g, '-').toLowerCase() : null;
}

function num(v) {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

// Match each saved row to digest rows. Raw normalized DOI is the primary DOI
// key; the slug comparison is the legacy fallback (the frozen snapshot has no
// digest doi column, so it relies on the slug).
function matchSaves(digest, saved) {
  const byId = new Map(), byPmid = new Map(), byDoi = new Map();
  const add = (map, key, row) => {
    if (!key) return;
    if (!map.has(key)) map.set(key, []);
    map.get(key).push(row);
  };
  for (const r of digest) {
    add(byId, String(r.paper_id).toLowerCase(), r);
    add(byPmid, r.pmid ? String(r.pmid) : null, r);
    add(byDoi, normalizeDoi(r.doi), r);
  }

  const savedIds = new Set();   // digest paper_ids matched by any save
  const unmatched = [];
  const multi = [];
  const via = { library_id: 0, pmid: 0, doi: 0, doi_slug: 0 };

  for (const s of saved) {
    const doi = normalizeDoi(s.doi) || normalizeDoi(s.paper_id);
    const hits = new Map();
    const take = (rows, how) => {
      for (const r of rows || []) if (!hits.has(r.paper_id)) hits.set(r.paper_id, how);
    };
    take(byId.get(String(s.paper_id).toLowerCase()), 'library_id');
    take(s.pmid ? byPmid.get(String(s.pmid)) : null, 'pmid');
    take(doi ? byDoi.get(doi) : null, 'doi');
    if (!hits.size) take(doi ? byId.get(doiSlug(doi)) : null, 'doi_slug');

    if (!hits.size) { unmatched.push({ paper_id: s.paper_id, pmid: s.pmid || null, doi }); continue; }
    if (hits.size > 1) multi.push({ paper_id: s.paper_id, digest_ids: [...hits.keys()] });
    via[[...hits.values()][0]]++;
    for (const id of hits.keys()) savedIds.add(id);
  }
  return { savedIds, unmatched, multi, via };
}

// ── Statistics ────────────────────────────────────────────────────────────────

// Mann-Whitney AUC with ties counted as one half. O(n log n) by ranks.
function auc(pos, neg) {
  if (!pos.length || !neg.length) return null;
  const all = pos.map(v => [v, 1]).concat(neg.map(v => [v, 0])).sort((a, b) => a[0] - b[0]);
  let rankSumPos = 0;
  for (let i = 0; i < all.length;) {
    let j = i;
    while (j < all.length && all[j][0] === all[i][0]) j++;
    const midRank = (i + 1 + j) / 2;
    for (let k = i; k < j; k++) if (all[k][1]) rankSumPos += midRank;
    i = j;
  }
  return (rankSumPos - pos.length * (pos.length + 1) / 2) / (pos.length * neg.length);
}

function rate(saved, stored) {
  return stored ? saved / stored : null;
}

function computeStats({ digest, saved, dismissed = [], saveEvents = null, vault = null, recentBatches = 8 }) {
  const { savedIds, unmatched, multi, via } = matchSaves(digest, saved);
  const isSaved = r => savedIds.has(r.paper_id);
  const rel = r => num(r.sonnet_relevance);
  const batches = new Set(digest.map(r => r.batch).filter(Boolean));
  const matchedSaves = digest.filter(isSaved).length;

  const scored = digest.filter(r => rel(r) !== null);
  const bins = BINS.map(b => {
    const rows = scored.filter(r => rel(r) >= b.lo && rel(r) < b.hi);
    const s = rows.filter(isSaved).length;
    return { bin: b.label, stored: rows.length, saved: s, rate: rate(s, rows.length) };
  });
  const missing = digest.filter(r => rel(r) === null);

  const thresholds = THRESHOLDS.map(t => {
    const rows = scored.filter(r => rel(r) >= t);
    const s = rows.filter(isSaved).length;
    return { threshold: t, savesRetained: s, savesTotal: matchedSaves, rows: rows.length,
      rowsPerBatch: batches.size ? rows.length / batches.size : null };
  });

  const bySource = new Map();
  for (const r of digest) {
    const k = r.source || '(none)';
    if (!bySource.has(k)) bySource.set(k, { source: k, stored: 0, saved: 0, atOrAbove45: 0 });
    const e = bySource.get(k);
    e.stored++;
    if (isSaved(r)) e.saved++;
    if (rel(r) !== null && rel(r) >= 4.5) e.atOrAbove45++;
  }
  const sources = [...bySource.values()]
    .map(e => ({ ...e, rate: rate(e.saved, e.stored) }))
    .sort((a, b) => b.stored - a.stored || a.source.localeCompare(b.source));

  const cohort = digest.filter(r => COHORT_COLUMNS.every(c => num(r[c]) !== null))
    .map(r => ({ ...Object.fromEntries(COHORT_COLUMNS.map(c => [c, num(r[c])])), saved: isSaved(r) }));
  const aucs = {};
  for (const [name, f] of Object.entries(AUC_SIGNALS)) {
    aucs[name] = auc(cohort.filter(r => r.saved).map(f), cohort.filter(r => !r.saved).map(f));
  }

  // Order batches by their newest added_date: labels mix ISO weeks (2026-W13)
  // and dates (2026-10-11), so the label alone does not sort.
  const batchTime = new Map();
  for (const r of digest) {
    if (!r.batch) continue;
    const t = r.added_date || r.batch;
    if (!batchTime.has(r.batch) || t > batchTime.get(r.batch)) batchTime.set(r.batch, t);
  }
  const dismissedSet = new Set(dismissed.map(d => d.batch));
  const recent = [...batches].sort((a, b) => batchTime.get(b).localeCompare(batchTime.get(a))).slice(0, recentBatches).map(b => {
    const rows = digest.filter(r => r.batch === b);
    return {
      batch: b,
      stored: rows.length,
      atOrAbove45: rows.filter(r => rel(r) !== null && rel(r) >= 4.5).length,
      biorxiv: rows.filter(r => r.source === 'bioRxiv').length,
      saved: rows.filter(isSaved).length,
      biorxivSaved: rows.filter(r => r.source === 'bioRxiv' && isSaved(r)).length,
      dismissed: dismissedSet.has(b),
    };
  });

  const out = {
    counts: { digestRows: digest.length, savedRows: saved.length, matchedSaves,
      batches: batches.size, dismissedBatches: dismissedSet.size },
    match: { via, unmatched, multiMatched: multi },
    bins,
    belowThreshold: { count: bins[0].stored, saved: bins[0].saved,
      batches: [...new Set(scored.filter(r => rel(r) < 3).map(r => r.batch))].sort() },
    missingScores: { count: missing.length, saved: missing.filter(isSaved).length },
    thresholds,
    sources,
    auc: { cohort: cohort.length, cohortSaved: cohort.filter(r => r.saved).length, ...aucs },
    recentBatches: recent,
    library: libraryOutcomes(saved, vault),
  };
  if (saveEvents) out.saveEvents = saveEventStats(saveEvents);
  return out;
}

function libraryOutcomes(saved, vault) {
  const lib = {
    queued: saved.filter(s => s.synced_to_vault === true).length,
    unqueued: saved.filter(s => s.synced_to_vault !== true).length,
    flaggedImported: saved.filter(s => s.vault_imported === true).length,
  };
  if (!vault) return lib;

  const found = saved.map(s => findInVault(vault, s));
  const inVault = found.filter(Boolean);
  const tiers = {};
  for (const v of inVault) tiers[v.tier] = (tiers[v.tier] || 0) + 1;
  return {
    ...lib,
    vaultFiles: vault.files,
    inVault: inVault.length,
    flaggedButMissing: saved.filter((s, i) => s.vault_imported === true && !found[i])
      .map(s => s.paper_id),
    presentButUnflagged: saved.filter((s, i) => s.vault_imported !== true && found[i]).length,
    fullText: inVault.filter(v => v.fullText).length,
    abstractOnly: inVault.filter(v => !v.fullText).length,
    tiers,
    integrated: inVault.filter(v => v.integrated).length,
  };
}

function findInVault(vault, s) {
  const doi = normalizeDoi(s.doi) || normalizeDoi(s.paper_id);
  return (s.pmid && vault.byPmid.get(String(s.pmid))) || (doi && vault.byDoi.get(doi)) || null;
}

function saveEventStats(events) {
  const ops = new Set(events.map(e => e.op_id));
  return {
    clickEvents: ops.size,
    uniquePapers: new Set(events.map(e => e.library_id)).size,
    newlySaved: events.filter(e => e.newly_saved).length,
    withExpanderOpen: events.filter(e => e.expander_open).length,
    first: events.length ? events.map(e => e.created_at).sort()[0] : null,
    last: events.length ? events.map(e => e.created_at).sort().pop() : null,
  };
}

// ── Inputs ────────────────────────────────────────────────────────────────────

// papers: [{ pmid, file, entrez: 'YYYY-MM-DD', title }] already limited to the window.
// searchHits: Map pmid -> [labels] from running the current searches on the
// never-fetched PMIDs.
function classifyMisses({ papers, digest, savedIds, seenPmids, searchHits = new Map() }) {
  const byPmid = new Map();
  for (const r of digest) if (r.pmid) byPmid.set(String(r.pmid), r);
  const out = { shown: [], belowDisplay: [], belowStore: [], neverFetchedMatched: [], neverFetchedNoSearch: [] };
  for (const p of papers) {
    const row = byPmid.get(p.pmid);
    if (row) {
      const rel = num(row.sonnet_relevance);
      const item = { ...p, relevance: rel, saved: savedIds.has(row.paper_id), source: row.source };
      (rel !== null && rel >= 4.5 ? out.shown : out.belowDisplay).push(item);
    } else if (seenPmids.has(p.pmid)) {
      out.belowStore.push(p);
    } else if (searchHits.has(p.pmid)) {
      out.neverFetchedMatched.push({ ...p, searches: searchHits.get(p.pmid) });
    } else {
      out.neverFetchedNoSearch.push(p);
    }
  }
  return out;
}

function readJson(file) {
  return JSON.parse(fs.readFileSync(file, 'utf8'));
}

function loadSnapshot(dir) {
  const dp = fs.readdirSync(dir).filter(f => /^dp\d+\.json$/.test(f)).sort();
  if (!dp.length) throw new Error(`no dp*.json in ${dir}`);
  return {
    digest: dp.flatMap(f => readJson(path.join(dir, f))),
    saved: readJson(path.join(dir, 'saved.json')),
    dismissed: fs.existsSync(path.join(dir, 'dismissed.json')) ? readJson(path.join(dir, 'dismissed.json')) : [],
  };
}

// GET only. PostgREST caps one response at 1000 rows, so page with Range.
function supabaseGet(urlPath, range) {
  const base = process.env.SUPABASE_URL;
  const key = process.env.SUPABASE_SERVICE_KEY;
  if (!base || !key) throw new Error('SUPABASE_URL and SUPABASE_SERVICE_KEY must be set');
  const url = new URL(urlPath, base);
  return new Promise((resolve, reject) => {
    https.get({
      hostname: url.hostname, path: url.pathname + url.search,
      headers: { apikey: key, Authorization: `Bearer ${key}`, Range: range, 'Range-Unit': 'items' },
    }, res => {
      let body = '';
      res.on('data', c => body += c);
      res.on('end', () => {
        if (res.statusCode >= 300) return reject(new Error(`GET ${url.pathname}: ${res.statusCode} ${body.slice(0, 300)}`));
        resolve(JSON.parse(body));
      });
      res.on('error', reject);
    }).on('error', reject);
  });
}

async function fetchAll(table, select, order = 'id.asc') {
  const rows = [];
  for (let from = 0; ; from += 1000) {
    const page = await supabaseGet(`/rest/v1/${table}?select=${select}&order=${order}`, `${from}-${from + 999}`);
    rows.push(...page);
    if (page.length < 1000) return rows;
  }
}

async function loadLive() {
  const [digest, saved, dismissed] = await Promise.all([
    fetchAll('digest_papers', 'paper_id,pmid,doi,batch,added_date,source,sonnet_relevance,sonnet_surprise,sonnet_combined,' +
      'embedding_core,embedding_methods,embedding_adjacent,embedding_combined,is_preprint'),
    fetchAll('papers', 'paper_id,pmid,doi,selected_date,status,synced_to_vault,vault_imported'),
    fetchAll('dismissed_batches', 'batch,dismissed_at', 'batch.asc'),
  ]);
  let saveEvents = null;
  try {
    saveEvents = await fetchAll('save_events', 'op_id,paper_id,library_id,batch,expander_open,newly_saved,created_at');
  } catch (e) {
    console.error(`save_events unavailable: ${e.message}`);
  }
  return { digest, saved, dismissed, saveEvents };
}

// Minimal frontmatter reader for the fields this report needs.
function loadVault(dir) {
  const byPmid = new Map(), byDoi = new Map();
  let files = 0;
  for (const f of fs.readdirSync(dir)) {
    if (!f.endsWith('.md')) continue;
    const text = fs.readFileSync(path.join(dir, f), 'utf8');
    const m = text.match(/^---\n([\s\S]*?)\n---/);
    if (!m) continue;
    files++;
    const field = k => (m[1].match(new RegExp(`^${k}:\\s*(.*)$`, 'm')) || [])[1]?.trim().replace(/^["']|["']$/g, '') || null;
    const entry = {
      file: f,
      fullText: field('full_text') === 'true',
      tier: field('enrichment_status') || 'unknown',
      integrated: !!field('integrated') && field('integrated') !== 'false',
    };
    const pmid = field('pmid');
    const doi = normalizeDoi(field('doi'));
    if (pmid && /^\d+$/.test(pmid)) byPmid.set(pmid, entry);
    if (doi) byDoi.set(doi, entry);
  }
  return { files, byPmid, byDoi };
}

function ncbiPost(endpoint, params) {
  const body = new URLSearchParams({ db: 'pubmed', retmode: 'json', ...params }).toString();
  return new Promise((resolve, reject) => {
    const req = https.request({
      hostname: 'eutils.ncbi.nlm.nih.gov', path: `/entrez/eutils/${endpoint}.fcgi`, method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'Content-Length': Buffer.byteLength(body) },
    }, res => {
      let d = '';
      res.on('data', c => d += c);
      res.on('end', () => {
        if (res.statusCode >= 300) return reject(new Error(`${endpoint}: ${res.statusCode} ${d.slice(0, 200)}`));
        resolve(JSON.parse(d));
      });
    });
    req.on('error', reject);
    req.end(body);
  });
}

const pause = ms => new Promise(r => setTimeout(r, ms));

// PubMed lookups for the miss audit: Entrez date and title for each vault PMID,
// then the current searches run against the never-fetched ones.
async function loadMissInputs({ vault, digest, days, seenFile }) {
  const seen = readJson(seenFile);
  const seenPmids = new Set(seen.pmids.map(String));
  const digestStart = digest.map(r => r.added_date).filter(Boolean).sort()[0]?.slice(0, 10) || '0000-00-00';
  const windowStart = [new Date(Date.now() - days * 864e5).toISOString().slice(0, 10), digestStart].sort()[1];
  const pmids = [...vault.byPmid.keys()];
  const papers = [];
  for (let i = 0; i < pmids.length; i += 200) {
    const r = (await ncbiPost('esummary', { id: pmids.slice(i, i + 200).join(',') })).result || {};
    for (const id of r.uids || []) {
      const h = Object.fromEntries((r[id].history || []).map(x => [x.pubstatus, x.date]));
      const entrez = (h.entrez || h.pubmed || '').slice(0, 10).replace(/\//g, '-');
      if (entrez >= windowStart) papers.push({ pmid: id, file: vault.byPmid.get(id).file, entrez, title: r[id].title || '' });
    }
    await pause(400);
  }
  const unfetched = papers.filter(p => !seenPmids.has(p.pmid) && !digest.some(r => String(r.pmid) === p.pmid));
  const searchHits = new Map();
  if (unfetched.length) {
    const { PUBMED_SEARCHES, JOURNAL_SWEEPS } = require('./poll-journals');
    const uid = `(${unfetched.map(p => `${p.pmid}[uid]`).join(' OR ')})`;
    const searches = [...JOURNAL_SWEEPS.map(j => [`Journal: ${j.label}`, j.journal]),
      ...PUBMED_SEARCHES.map(q => [`PubMed: ${q.label}`, q.term])];
    for (const [label, term] of searches) {
      const ids = (await ncbiPost('esearch', { term: `(${term}) AND ${uid}`, retmax: '1000' })).esearchresult?.idlist || [];
      for (const id of ids) searchHits.set(id, [...(searchHits.get(id) || []), label]);
      await pause(400);
    }
  }
  return { papers, seenPmids, searchHits, windowStart };
}

function scoringConfigVersion() {
  const { CONFIG, SCORING_PROMPT } = require('./score-papers');
  const topicsMod = require('./topics');
  const hash = crypto.createHash('sha256').update(SCORING_PROMPT).update(JSON.stringify(CONFIG)).digest('hex');
  return {
    hash: hash.slice(0, 12),
    relevanceThreshold: CONFIG.relevanceThreshold,
    topByEmbedding: CONFIG.topByEmbedding,
    // The search set has its own version, and the topics file its own
    // content hash (history excluded).
    discoveryVersion: topicsMod.discoveryVersion().slice(0, 12),
    topicsHash: topicsMod.contentHash(topicsMod.loadForRun()).slice(0, 12),
  };
}

// ── Output ────────────────────────────────────────────────────────────────────

const pct = v => v === null ? 'n/a' : `${(v * 100).toFixed(1)}%`;
const f3 = v => v === null ? 'n/a' : v.toFixed(3);

function formatReport(meta, s) {
  const L = [];
  const table = (head, rows) => {
    L.push(`| ${head.join(' | ')} |`, `|${head.map(() => '---').join('|')}|`);
    for (const r of rows) L.push(`| ${r.join(' | ')} |`);
    L.push('');
  };
  L.push(`# Research digest stats`, '',
    `Observed ${meta.observed} from ${meta.input}. Scoring config ${meta.config.hash} ` +
    `(threshold ${meta.config.relevanceThreshold}, topByEmbedding ${meta.config.topByEmbedding}), ` +
    `discovery ${meta.config.discoveryVersion}, topics ${meta.config.topicsHash} ` +
    `(this is the current code, not necessarily the config each row was scored under; per-run values are in runs/*/run-report.json).`, '');
  const c = s.counts;
  L.push(`Digest rows ${c.digestRows} in ${c.batches} batches (${c.dismissedBatches} dismissed). ` +
    `Saved rows ${c.savedRows}, matched ${c.matchedSaves} digest rows ` +
    `(via library id ${s.match.via.library_id}, PMID ${s.match.via.pmid}, DOI ${s.match.via.doi}, DOI slug ${s.match.via.doi_slug}).`, '');
  if (s.match.unmatched.length) L.push(`Unmatched saves (${s.match.unmatched.length}): ${s.match.unmatched.map(u => u.paper_id).join(', ')}`, '');
  if (s.match.multiMatched.length) L.push(`Saves matching more than one digest row (${s.match.multiMatched.length}): ` +
    s.match.multiMatched.map(m => `${m.paper_id} -> ${m.digest_ids.join(' + ')}`).join('; '), '');

  L.push('## Save rate by Sonnet relevance', '');
  table(['Bin', 'Stored', 'Saved', 'Rate'], s.bins.map(b => [b.bin, b.stored, b.saved, pct(b.rate)]));
  L.push(`Below 3.0: ${s.belowThreshold.count} rows (${s.belowThreshold.saved} saved) in batches ${s.belowThreshold.batches.join(', ') || 'none'}. ` +
    `Missing relevance score: ${s.missingScores.count} rows (${s.missingScores.saved} saved).`, '');

  L.push('## Threshold what-if', '');
  table(['Threshold', 'Saves retained', 'Rows at/above', 'Rows per batch'], s.thresholds.map(t =>
    [t.threshold.toFixed(1), `${t.savesRetained}/${t.savesTotal} (${pct(rate(t.savesRetained, t.savesTotal))})`,
      t.rows, t.rowsPerBatch === null ? 'n/a' : t.rowsPerBatch.toFixed(1)]));

  L.push(`## AUC (common cohort ${s.auc.cohort} rows, ${s.auc.cohortSaved} saved)`, '');
  table(['Signal', 'AUC'], Object.keys(AUC_SIGNALS).map(k => [k, f3(s.auc[k])]));

  L.push('## By source (first-discovery attribution)', '');
  table(['Source', 'Stored', 'Saved', 'Rate', '>=4.5'], s.sources.map(e => [e.source, e.stored, e.saved, pct(e.rate), e.atOrAbove45]));

  L.push('## Recent batches', '');
  table(['Batch', 'Stored', '>=4.5', 'bioRxiv', 'Saved', 'bioRxiv saved', 'Dismissed'], s.recentBatches.map(b =>
    [b.batch, b.stored, b.atOrAbove45, b.biorxiv, b.saved, b.biorxivSaved, b.dismissed ? 'yes' : '']));

  if (s.saveEvents) {
    const e = s.saveEvents;
    L.push('## Save events', '', `${e.clickEvents} click events, ${e.uniquePapers} unique papers, ${e.newlySaved} newly saved, ` +
      `${e.withExpanderOpen} with the lower-score expander open (${e.first || 'n/a'} to ${e.last || 'n/a'}).`, '');
  }

  const l = s.library;
  L.push('## Library and vault outcomes', '',
    `Queued ${l.queued}, not queued ${l.unqueued}, flagged imported ${l.flaggedImported}.`);
  if (l.vaultFiles !== undefined) {
    L.push(`Vault (${l.vaultFiles} files): ${l.inVault} saved papers present; full text ${l.fullText}, abstract only ${l.abstractOnly}; ` +
      `integrated ${l.integrated}. Tiers: ${Object.entries(l.tiers).map(([k, v]) => `${k} ${v}`).join(', ')}.`,
    `Flagged imported but no vault file: ${l.flaggedButMissing.length}${l.flaggedButMissing.length ? ` (${l.flaggedButMissing.join(', ')})` : ''}. ` +
      `Present but not flagged: ${l.presentButUnflagged}.`);
  }
  L.push('');

  if (s.misses) {
    const m = s.misses;
    const name = p => p.file.replace(/\.md$/, '');
    L.push(`## Miss audit: vault papers entered in PubMed since ${m.windowStart}`, '');
    table(['Outcome', 'Papers'], [
      ['Shown (>= 4.5)', `${m.shown.length} (${m.shown.filter(p => p.saved).length} saved from the digest)`],
      ['Stored below the 4.5 display cutoff', m.belowDisplay.length],
      ['Fetched, scored below 3.0', m.belowStore.length],
      ['Never fetched, a current search matches', m.neverFetchedMatched.length],
      ['Never fetched, no search matches', m.neverFetchedNoSearch.length],
    ]);
    for (const p of m.belowDisplay) L.push(`- below display ${p.relevance}: ${name(p)} (${p.source})`);
    for (const p of m.belowStore) L.push(`- scored below 3.0: ${name(p)}`);
    for (const p of m.neverFetchedMatched) L.push(`- never fetched (${p.entrez}), matches ${p.searches.join('; ')}: ${name(p)}`);
    for (const p of m.neverFetchedNoSearch) L.push(`- never fetched (${p.entrez}), no search: ${name(p)}`);
    L.push('');
  }
  return L.join('\n');
}

// ── Main ──────────────────────────────────────────────────────────────────────

function argValue(name) {
  const i = process.argv.indexOf(name);
  return i >= 0 ? process.argv[i + 1] : null;
}

async function main() {
  const snapshot = argValue('--snapshot');
  const vaultDir = process.argv.includes('--no-vault') ? null : (argValue('--vault') || DEFAULT_VAULT);
  const data = snapshot ? loadSnapshot(snapshot) : await loadLive();
  const vault = vaultDir && fs.existsSync(vaultDir) ? loadVault(vaultDir) : null;
  const stats = computeStats({ ...data, vault, recentBatches: Number(argValue('--batches')) || 8 });
  if (process.argv.includes('--misses')) {
    if (!vault) throw new Error('--misses needs the vault');
    const days = Number(argValue('--misses')) || 180;
    const seenFile = path.resolve(__dirname, '../data/seen-pmids.json');
    const inputs = await loadMissInputs({ vault, digest: data.digest, days, seenFile });
    stats.misses = { windowStart: inputs.windowStart,
      ...classifyMisses({ ...inputs, digest: data.digest, savedIds: matchSaves(data.digest, data.saved).savedIds }) };
  }
  const meta = {
    observed: new Date().toISOString(),
    input: snapshot ? `snapshot ${snapshot}` : `live ${process.env.SUPABASE_URL}`,
    vault: vault ? vaultDir : null,
    config: scoringConfigVersion(),
  };
  if (process.argv.includes('--json')) console.log(JSON.stringify({ meta, ...stats }, null, 2));
  else console.log(formatReport(meta, stats));
}

module.exports = { normalizeDoi, doiSlug, matchSaves, auc, computeStats, loadVault, saveEventStats, classifyMisses };

if (require.main === module) {
  main().catch(err => { console.error(err.message); process.exit(1); });
}
