#!/usr/bin/env node
/**
 * poll-journals.js: PubMed + bioRxiv literature poller.
 *
 * Runs PubMed journal sweeps + keyword searches + a bioRxiv pre-filter,
 * deduplicates against data/seen-pmids.json (persistent across runs), scores
 * by keyword tier, and (with --score) embeds candidates for downstream scoring
 * by score-with-claude.js.
 *
 * Where the configuration lives:
 *   config/topics.json            PubMed keyword searches, one list per research
 *                                 topic (rendered by topics.js; also the FOCUS
 *                                 AREAS of the scoring prompt). Edit it only with
 *                                 topic-apply.js.
 *   config/journals-config.json   journal sweeps, keyword tiers for the bioRxiv
 *                                 pre-filter, polling window and cap.
 * Copy each from its .example file and edit for your field.
 *
 * Usage:
 *   node poll-journals.js                  # dry run (print only)
 *   node poll-journals.js --commit         # write to Supabase
 *   node poll-journals.js --commit --score # + embed for downstream LLM scoring
 *   node poll-journals.js --since 2026-09-01 [--only <topic-id>] --commit --score   # backfill
 *
 * Required env (with --commit): SUPABASE_URL, SUPABASE_SERVICE_KEY.
 * Required env (with --score):  OPENROUTER_API_KEY.
 * Optional env: DIGEST_JOURNALS_CONFIG (path override), DIGEST_USER_AGENT.
 */

const https = require('https');
const fs = require('fs');
const path = require('path');
const supabase = require('./supabase-client');
const runCtx = require('./digest-run');

const { decodeEntities } = require('./text-utils');

// Research interests as data. Loaded here, at top level and OUTSIDE the
// optional-scoring try/catch below, so a configuration error aborts the
// process before any PubMed fetch, seen-set change or Supabase write and can
// never fall into the keyword-only fallback. loadForRun() snapshots the
// validated file into $DIGEST_RUN_DIR/topics.json; score-with-claude.js (a
// separate process) reads that same snapshot.
const topicsMod = require('./topics');
const TOPICS = topicsMod.loadForRun();

// Optional AI scoring pipeline
let scorePapersModule = null;
try {
  scorePapersModule = require('./score-papers');
} catch { /* scoring module not available */ }

// ── Config ────────────────────────────────────────────────────────────────────

const PIPELINE_DIR = path.resolve(__dirname, '..');
const CONFIG_PATH = process.env.DIGEST_JOURNALS_CONFIG
  ? path.resolve(process.env.DIGEST_JOURNALS_CONFIG)
  : path.join(PIPELINE_DIR, 'config', 'journals-config.json');
const CONFIG_EXAMPLE = path.join(PIPELINE_DIR, 'config', 'journals-config.example.json');

function loadConfig() {
  let file = CONFIG_PATH;
  if (!fs.existsSync(file)) {
    if (!fs.existsSync(CONFIG_EXAMPLE)) throw new Error(`Neither ${CONFIG_PATH} nor ${CONFIG_EXAMPLE} exists.`);
    console.warn(`WARNING: ${CONFIG_PATH} not found; using ${CONFIG_EXAMPLE}.`);
    file = CONFIG_EXAMPLE;
  }
  const cfg = JSON.parse(fs.readFileSync(file, 'utf8'));
  // Searches moved to config/topics.json. Refuse a stale key rather than
  // silently ignoring searches someone expects to run.
  if (Array.isArray(cfg.pubmed_searches) && cfg.pubmed_searches.length) {
    throw new Error(`${file}: "pubmed_searches" moved to config/topics.json (one list per topic). ` +
      'Move each search into a topic with scripts/topic-apply.js, then delete the key.');
  }
  return cfg;
}

const config = loadConfig();

// Journal sweeps: every paper from these journals in the window (no keyword
// filter). Use the MEDLINE abbreviation with [ta] when the full title with
// [journal] returns nothing: a sweep that silently matches nothing looks
// exactly like a quiet week.
const JOURNAL_SWEEPS = config.journal_sweeps || [];

// Excluding livestock and aquaculture keeps animal-science papers out of
// searches that use broad terms. Kept here for drafting new searches
// (topic-check.js); the configured terms carry their exclusions inline so
// topics.json stays a plain data file.
const EXCLUDE_LIVESTOCK = 'NOT (cattle[tiab] OR bovine[tiab] OR swine[tiab] OR poultry[tiab] OR broiler[tiab] OR fish[tiab] OR shrimp[tiab] OR aquaculture[tiab] OR porcine[tiab])';

// Keyword searches come from config/topics.json, ordered by each search's
// integer `order`. Search order matters: first-discovery source attribution
// follows it.
const PUBMED_SEARCHES = topicsMod.buildPubmedSearches(TOPICS);

// Searches window on Entrez date (when a record entered PubMed), not
// publication date. With pdat, a paper whose listed date was more than a few
// days before it was indexed (issue-month dates, late indexing) fell outside
// every weekly window and was never fetched: about a third of matching papers
// in one six-week audit. The seen-set absorbs the overlap between consecutive
// 10-day windows.
const PUBMED_RELDAYS = config.pubmed_reldays || 10;
const PUBMED_MAX     = config.pubmed_max || 500;   // per search; a hit count above this is logged as truncated
const BACKFILL_MAX   = 5000;                        // per search with --since
const USER_AGENT     = process.env.DIGEST_USER_AGENT || 'ai-literature-os-digest/1.0';

const SEEN_FILE = path.resolve(__dirname, '../data/seen-pmids.json');

// Keyword tiers drive the pre-filter score (bioRxiv is filtered on it; PubMed
// search hits are kept at medium or above). Prefix a short abbreviation with
// '~' for a word-boundary match.
const KEYWORD_TIERS = config.keyword_tiers || { high: [], medium: [] };

const RELEVANCE_ORDER = { low: 0, medium: 1, high: 2 };

// ── Helpers ───────────────────────────────────────────────────────────────────

// opts.strict (bioRxiv): time out after opts.timeoutMs and reject on any
// non-2xx status. Without it, behaviour is unchanged for PubMed callers.
function fetch(url, opts = {}) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { headers: { 'User-Agent': USER_AGENT } }, res => {
      if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
        res.resume();
        return fetch(res.headers.location, opts).then(resolve).catch(reject);
      }
      if (opts.strict && res.statusCode >= 300) {
        res.resume();
        return reject(new Error(`HTTP ${res.statusCode}`));
      }
      if (res.statusCode === 403 || res.statusCode === 404) {
        resolve(''); // skip blocked feeds gracefully
        res.resume();
        return;
      }
      let data = '';
      res.on('data', chunk => data += chunk);
      res.on('end', () => resolve(data));
      res.on('error', reject);
    }).on('error', reject);
    if (opts.timeoutMs) req.setTimeout(opts.timeoutMs, () => req.destroy(new Error(`timeout after ${opts.timeoutMs} ms`)));
  });
}

function getBatchLabel(date) {
  // Date-based batch labels (YYYY-MM-DD) instead of ISO week
  return new Date(date).toISOString().slice(0, 10);
}

function kwMatch(text, kw) {
  if (kw.startsWith('~')) {
    // Word-boundary match for short abbreviations
    const term = kw.slice(1).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return new RegExp(`\\b${term}\\b`).test(text);
  }
  return text.includes(kw);
}

function scoreRelevance(paper) {
  const text = `${paper.title} ${paper.abstract}`.toLowerCase();
  let score = 0;
  const matched = [];

  for (const kw of (KEYWORD_TIERS.high || [])) {
    if (kwMatch(text, kw)) { score += 3; matched.push(kw.replace(/^~/, '')); }
  }
  for (const kw of (KEYWORD_TIERS.medium || [])) {
    if (kwMatch(text, kw)) { score += 1; matched.push(kw.replace(/^~/, '')); }
  }

  const normalized = Math.min(score / 10, 1.0);
  let label = 'low';
  if (normalized >= 0.6) label = 'high';
  else if (normalized >= 0.3) label = 'medium';

  return { score: normalized, label, matched: [...new Set(matched)] };
}

function makePaperEntry(paper, relevance) {
  const pubmedSearch = paper.pmid
    ? `https://pubmed.ncbi.nlm.nih.gov/${paper.pmid}/`
    : `https://pubmed.ncbi.nlm.nih.gov/?term=${encodeURIComponent(paper.doi)}`;

  return {
    id: paper.doi
      ? paper.doi.replace(/\//g, '_').replace(/\./g, '-')
      : `pmid_${paper.pmid}`,
    title: paper.title,
    authors: paper.authors,
    journal: paper.journal,
    year: (paper.date || '').slice(0, 4),
    date: paper.date || '',
    doi: paper.doi || null,
    pmid: paper.pmid || null,
    url: pubmedSearch,
    doiUrl: paper.doi ? `https://doi.org/${paper.doi}` : null,
    abstract: paper.abstract || null,
    relevance: relevance.label,
    relevanceScore: parseFloat(relevance.score.toFixed(2)),
    tags: relevance.matched.slice(0, 5),
    source: paper.source || paper.journal,
    addedDate: new Date().toISOString().slice(0, 10),
    batch: getBatchLabel(new Date()),
  };
}

// ── Seen-PMID persistent store ────────────────────────────────────────────────

function loadSeen() {
  try {
    const data = JSON.parse(fs.readFileSync(SEEN_FILE, 'utf8'));
    return {
      pmids: new Set(data.pmids || []),
      dois:  new Set(data.dois  || []),
    };
  } catch {
    return { pmids: new Set(), dois: new Set() };
  }
}

function seenPayload(seen) {
  return {
    updated: new Date().toISOString().slice(0, 10),
    pmids: [...seen.pmids].sort(),
    dois:  [...seen.dois].sort(),
  };
}

// Stage seen-set additions in the run directory. Committed to SEEN_FILE only
// after downstream Supabase writes succeed (commitSeen below). This prevents
// a partial failure from permanently skipping candidates that never reached
// Supabase.
function stageSeen(runDir, seen) {
  runCtx.writePendingSeen(runDir, 'pmids', seenPayload(seen));
}

function commitSeen(runDir) {
  return runCtx.commitSeen(runDir, 'pmids', SEEN_FILE);
}

function isSeen(seen, paper) {
  if (paper.doi  && seen.dois.has(paper.doi))   return true;
  if (paper.pmid && seen.pmids.has(paper.pmid)) return true;
  return false;
}

function markSeen(seen, paper) {
  if (paper.doi)  seen.dois.add(paper.doi);
  if (paper.pmid) seen.pmids.add(paper.pmid);
}

// ── PubMed ────────────────────────────────────────────────────────────────────

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

// window: { since: 'YYYY-MM-DD' } for a backfill, otherwise the last PUBMED_RELDAYS.
function pubmedSearchUrl(term, window = {}) {
  const range = window.since
    ? `&mindate=${window.since.replace(/-/g, '/')}&maxdate=3000/01/01`
    : `&reldate=${PUBMED_RELDAYS}`;
  return `https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pubmed` +
    `&term=${encodeURIComponent(term)}${range}&datetype=edat` +
    `&retmax=${window.since ? BACKFILL_MAX : PUBMED_MAX}&retmode=json`;
}

async function pubmedSearch(term, window) {
  const res = await fetch(pubmedSearchUrl(term, window));
  if (!res) return { ids: [], count: 0 };
  const data = JSON.parse(res);
  const ids = data.esearchresult?.idlist || [];
  return { ids, count: Number(data.esearchresult?.count) || ids.length };
}

async function pubmedFetch(pmids) {
  if (!pmids.length) return [];
  const url = `https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed` +
    `&id=${pmids.join(',')}&retmode=xml`;
  const xml = await fetch(url);
  return parsePubMedXML(xml || '');
}

function parsePubMedXML(xml) {
  const papers = [];
  const articles = [...xml.matchAll(/<PubmedArticle>([\s\S]*?)<\/PubmedArticle>/g)];

  for (const match of articles) {
    const block = match[1];

    const getTag = (tag) => {
      const m = block.match(new RegExp(`<${tag}[^>]*>([^<]*)</${tag}>`));
      return m ? m[1].trim() : '';
    };

    const pmid = getTag('PMID');
    // Entities (numeric and named) are decoded at ingest; the site escapes on render.
    const title = decodeEntities(block.match(/<ArticleTitle>([\s\S]*?)<\/ArticleTitle>/)?.[1]
      .replace(/<[^>]+>/g, '').trim() || '');

    const abstractBlocks = [...block.matchAll(/<AbstractText[^>]*>([\s\S]*?)<\/AbstractText>/g)];
    const abstract = decodeEntities(abstractBlocks.map(m => m[1].replace(/<[^>]+>/g, '').trim()).join(' '));

    const authorBlocks = [...block.matchAll(/<Author[^>]*>([\s\S]*?)<\/Author>/g)];
    const authors = authorBlocks.map(ab => {
      const last = decodeEntities(ab[1].match(/<LastName>([^<]*)<\/LastName>/)?.[1] || '');
      const fore = decodeEntities(ab[1].match(/<ForeName>([^<]*)<\/ForeName>/)?.[1] || '');
      return fore ? `${fore} ${last}` : last;
    }).filter(Boolean);

    const doiMatch = block.match(/<ArticleId IdType="doi">([^<]*)<\/ArticleId>/);
    const doi = doiMatch ? doiMatch[1].trim() : '';
    const journal = decodeEntities(block.match(/<Title>([\s\S]*?)<\/Title>/)?.[1]?.trim() || '');

    const year  = getTag('Year')  || new Date().getFullYear().toString();
    const month = getTag('Month') || '01';
    const day   = getTag('Day')   || '01';
    const monthNum = isNaN(month) ? new Date(`${month} 1`).getMonth() + 1 : parseInt(month);
    const date = `${year}-${String(monthNum).padStart(2,'0')}-${String(day).padStart(2,'0')}`;

    if (!title || !pmid) continue;
    papers.push({ title, authors, doi, pmid, journal, date, abstract, link: `https://pubmed.ncbi.nlm.nih.gov/${pmid}/` });
  }

  return papers;
}


// ── bioRxiv ───────────────────────────────────────────────────────────────────

function toISODate(d) {
  return d.toISOString().slice(0, 10);
}

// The details endpoint returns at most 30 records per call whatever the URL
// says: the 4th path segment is the output format, not a page size. Page by
// records actually returned until the reported total is reached. Until
// October 2026 this loop asked for 100, got 30, and stopped, so it saw about
// 1% of the preprints in the window.
const BIORXIV_MAX_PAGES = 200;   // ~6,000 records; a 10-day window is ~80 pages
const BIORXIV_ATTEMPTS  = 3;     // per page, with linear backoff
const BIORXIV_TIMEOUT   = 30000;

async function fetchBioRxivPage(fromDate, toDate, cursor) {
  const url = `https://api.biorxiv.org/details/biorxiv/${fromDate}/${toDate}/${cursor}/json`;
  const data = JSON.parse(await fetch(url, { strict: true, timeoutMs: BIORXIV_TIMEOUT }));
  const msg = data.messages?.[0] || {};
  const collection = data.collection || [];
  // An empty window answers {"status":"no posts found"} with no total.
  if (msg.status !== 'ok' && !collection.length) return { collection: [], total: 0, status: msg.status || 'missing' };
  return { collection, total: Number(msg.total) || 0, status: msg.status };
}

async function fetchBioRxiv(seen, opts = {}) {
  const fetchPage = opts.fetchPage || fetchBioRxivPage;
  const pause = opts.sleep || sleep;
  const now = opts.now || new Date();
  const from = new Date(now);
  from.setDate(from.getDate() - PUBMED_RELDAYS);
  const fromDate = toISODate(from);
  const toDate = toISODate(now);

  console.log(`\nbioRxiv: fetching ${fromDate} → ${toDate}...`);

  const stats = {
    from: fromDate, to: toDate, pages: 0, total: null, records: 0, unique: 0,
    revisions: 0, alreadySeen: 0, lowFiltered: 0, survivors: 0,
    complete: false, truncatedAtMaxPages: false, error: null,
  };
  const records = [];

  for (let cursor = 0; stats.total === null || cursor < stats.total;) {
    if (stats.pages >= BIORXIV_MAX_PAGES) { stats.truncatedAtMaxPages = true; break; }
    let page = null;
    for (let attempt = 1; attempt <= BIORXIV_ATTEMPTS && !page; attempt++) {
      try {
        page = await fetchPage(fromDate, toDate, cursor);
      } catch (e) {
        stats.error = `cursor ${cursor}: ${e.message}`;
        console.error(`  bioRxiv fetch error at cursor ${cursor} (attempt ${attempt}/${BIORXIV_ATTEMPTS}): ${e.message}`);
        if (attempt < BIORXIV_ATTEMPTS) await pause(2000 * attempt);
      }
    }
    if (!page) break;   // keep what was fetched; stats.complete stays false
    stats.error = null;
    stats.pages++;
    stats.total = page.total;
    if (!page.collection.length) break;
    records.push(...page.collection);
    cursor += page.collection.length;
    if (cursor < stats.total) await pause(300); // polite paging
  }
  stats.records = records.length;
  stats.complete = !stats.error && !stats.truncatedAtMaxPages && stats.records >= (stats.total || 0);

  // A DOI appears once per version posted in the window; keep the latest.
  const latest = new Map();
  for (const item of records) {
    const key = item.doi || item.title;
    const prev = latest.get(key);
    if (!prev || Number(item.version) > Number(prev.version)) latest.set(key, item);
  }
  stats.unique = latest.size;

  const newPapers = [];
  for (const item of latest.values()) {
    const doi = item.doi || '';
    const title = decodeEntities(item.title || '');

    // Deduplication: skip if DOI or title already seen
    const normTitle = title.toLowerCase().replace(/[^a-z0-9]/g, '');
    if ((doi && seen.dois.has(doi)) || (normTitle && seen._bioTitles && seen._bioTitles.has(normTitle))) {
      stats.alreadySeen++;
      continue;
    }

    // Parse authors from semicolon-separated string
    const authors = typeof item.authors === 'string'
      ? item.authors.split(';').map(a => a.trim()).filter(Boolean)
      : (Array.isArray(item.authors) ? item.authors : []);

    const paper = {
      title,
      authors,
      doi,
      pmid: null,
      journal: 'bioRxiv',
      date: item.date || '',
      abstract: decodeEntities(item.abstract || ''),
      source: 'bioRxiv',
      isPreprint: true,
    };

    // Pre-filter: only keep medium/high relevance
    const relevance = scoreRelevance(paper);
    if (relevance.label === 'low') {
      stats.lowFiltered++;
      continue;
    }

    // Mark seen now (before full entry creation) to prevent intra-batch dupes
    if (doi) seen.dois.add(doi);
    if (!seen._bioTitles) seen._bioTitles = new Set();
    seen._bioTitles.add(normTitle);
    if (Number(item.version) > 1) stats.revisions++;

    const entry = makePaperEntry(paper, relevance);
    // Override fields specific to bioRxiv
    entry.source = 'bioRxiv';
    entry.isPreprint = true;
    entry.pmid = null;
    entry.url = doi ? `https://doi.org/${doi}` : '';
    entry.doiUrl = entry.url;

    console.log(`  [NEW ${relevance.label.toUpperCase()}] ${title.slice(0, 70)}`);
    if (relevance.matched.length) console.log(`         keywords: ${relevance.matched.slice(0,4).join(', ')}`);
    newPapers.push(entry);
  }
  stats.survivors = newPapers.length;

  console.log(`  bioRxiv: ${stats.pages} pages, ${stats.records}/${stats.total ?? '?'} records, ${stats.unique} unique DOIs, ` +
    `${stats.alreadySeen} already seen, ${stats.lowFiltered} filtered (low relevance), ${stats.survivors} kept ` +
    `(${stats.revisions} revisions)${stats.complete ? '' : ' — INCOMPLETE'}`);
  if (stats.error) console.error(`  bioRxiv: stopped early, ${stats.error}`);
  if (stats.truncatedAtMaxPages) console.error(`  bioRxiv: stopped at ${BIORXIV_MAX_PAGES} pages`);
  return { papers: newPapers, stats };
}

// ── Main ──────────────────────────────────────────────────────────────────────

async function main() {
  const commit = process.argv.includes('--commit');
  const useScoring = process.argv.includes('--score') && scorePapersModule !== null;
  // --since YYYY-MM-DD: one-off backfill. Same PubMed searches over a longer
  // Entrez-date window; bioRxiv is skipped. The seen-set keeps it to papers
  // earlier runs never fetched, and they land in today's batch.
  const sinceArg = process.argv[process.argv.indexOf('--since') + 1];
  const since = process.argv.includes('--since') ? sinceArg : null;
  if (since !== null && !/^\d{4}-\d{2}-\d{2}$/.test(since || '')) {
    console.error('--since needs a date, YYYY-MM-DD');
    process.exit(1);
  }
  const window = since ? { since } : {};
  // --only <topic-id>: run only that topic's searches (no journal sweeps, no
  // bioRxiv). For a backfill of a new topic with --since; run it as a dry run
  // first to see the candidate count against the 500 topByEmbedding cut.
  const only = process.argv.includes('--only') ? process.argv[process.argv.indexOf('--only') + 1] : null;
  if (only !== null && !TOPICS.topics.some(t => t.id === only && t.status !== 'retired')) {
    console.error(`--only: no active or fading topic with id "${only}" in config/topics.json`);
    process.exit(1);
  }
  const sweeps = only ? [] : JOURNAL_SWEEPS;
  const searches = only
    ? topicsMod.searchesWithTopic(TOPICS).filter(s => s.topicId === only).map(s => ({ label: s.label, term: s.term }))
    : PUBMED_SEARCHES;
  const pubmedTruncated = [];
  const searchIds = async (label, term) => {
    const { ids, count } = await pubmedSearch(term, window);
    console.log(`  Found ${ids.length} PMIDs${count > ids.length ? ` of ${count}, TRUNCATED` : ''}`);
    if (count > ids.length) pubmedTruncated.push({ label, count, fetched: ids.length });
    return ids;
  };

  // The shipped example topics are for dry runs only: committing would mark
  // real papers seen under somebody else's research interests.
  if (commit && topicsMod.isExample(TOPICS)) {
    console.error('Refusing --commit with config/topics.example.json. Copy it to config/topics.json and edit it for your field.');
    process.exit(1);
  }

  const runDir = runCtx.getRunDir();
  console.log(`Run dir: ${runDir}`);

  // Load persistent seen-set (cross-run deduplication)
  const seen = loadSeen();

  console.log(`Seen PMIDs: ${seen.pmids.size} | Seen DOIs: ${seen.dois.size}`);

  const newPapers = [];

  // ── Journal sweeps (PubMed — all papers from core journals) ────────────────
  for (const sweep of sweeps) {
    console.log(`\nJournal sweep: ${sweep.label}...`);
    const pmids = await searchIds(sweep.label, sweep.journal);
    if (!pmids.length) { await sleep(400); continue; }

    const unseenPmids = pmids.filter(id => !seen.pmids.has(id));
    console.log(`  Unseen: ${unseenPmids.length}`);
    if (!unseenPmids.length) { await sleep(400); continue; }

    await sleep(400);
    const papers = await pubmedFetch(unseenPmids);

    for (const paper of papers) {
      if (isSeen(seen, paper)) continue;
      markSeen(seen, paper);

      const relevance = scoreRelevance(paper);
      const entry = makePaperEntry(paper, relevance);
      entry.source = `Journal: ${sweep.label}`;

      console.log(`  [NEW ${relevance.label.toUpperCase()}] ${paper.title.slice(0, 70)}`);
      if (relevance.matched.length) console.log(`         keywords: ${relevance.matched.slice(0,4).join(', ')}`);
      newPapers.push(entry);
    }
    await sleep(400);
  }

  // ── PubMed keyword searches ────────────────────────────────────────────────
  for (const search of searches) {
    console.log(`\nPubMed: "${search.label}"...`);
    const pmids = await searchIds(search.label, search.term);
    if (!pmids.length) { await sleep(400); continue; }

    // Filter already-seen PMIDs before fetching
    const unseenPmids = pmids.filter(id => !seen.pmids.has(id));
    console.log(`  Unseen: ${unseenPmids.length}`);
    if (!unseenPmids.length) { await sleep(400); continue; }

    await sleep(400);
    const papers = await pubmedFetch(unseenPmids);

    for (const paper of papers) {
      if (isSeen(seen, paper)) continue;
      markSeen(seen, paper);

      const relevance = scoreRelevance(paper);
      // PubMed keyword hits: minimum 'medium' (deliberate search = intentional signal)
      if (relevance.label === 'low') { relevance.label = 'medium'; relevance.score = Math.max(relevance.score, 0.3); }

      const entry = makePaperEntry(paper, relevance);
      entry.source = `PubMed: ${search.label}`;
      entry.url = paper.link;

      console.log(`  [NEW ${relevance.label.toUpperCase()}] ${paper.title.slice(0, 70)}`);
      newPapers.push(entry);
    }
    await sleep(400);
  }


  // ── bioRxiv search (runs AFTER PubMed so PubMed versions take dedup precedence) ──
  const { papers: bioRxivPapers, stats: bioRxivStats } = (since || only)
    ? { papers: [], stats: { skipped: only ? `only ${only}` : 'backfill' } }
    : await fetchBioRxiv(seen);
  for (const entry of bioRxivPapers) {
    // DOI already added to seen inside fetchBioRxiv
    if (entry.pmid) seen.pmids.add(entry.pmid);
    newPapers.push(entry);
  }

  // Carried on every poll-journals run-report event.
  const reportBase = {
    sources: {
      journals: newPapers.filter(p => p.source.startsWith('Journal: ')).length,
      pubmed: newPapers.filter(p => p.source.startsWith('PubMed: ')).length,
      biorxiv: bioRxivPapers.length,
    },
    biorxiv: bioRxivStats,
    pubmedWindow: since ? `edat since ${since}` : `edat last ${PUBMED_RELDAYS} days`,
    ...(only ? { only } : {}),
    pubmedTruncated,
    // Run-level configuration record. The topics snapshot itself is
    // $DIGEST_RUN_DIR/topics.json.
    topicsHash: topicsMod.contentHash(TOPICS).slice(0, 12),
    scoringVersion: scorePapersModule ? topicsMod.scoringVersion(scorePapersModule.SCORING_PROMPT, scorePapersModule.CONFIG).slice(0, 12) : null,
    discoveryVersion: topicsMod.discoveryVersion(PUBMED_SEARCHES, JOURNAL_SWEEPS).slice(0, 12),
  };

  // ── Summary ────────────────────────────────────────────────────────────────
  console.log(`\n── Summary ─────────────────────────`);
  console.log(`New papers found: ${newPapers.length}`);
  console.log(`  High:   ${newPapers.filter(p => p.relevance === 'high').length}`);
  console.log(`  Medium: ${newPapers.filter(p => p.relevance === 'medium').length}`);
  console.log(`  Low:    ${newPapers.filter(p => p.relevance === 'low').length}`);

  if (newPapers.length === 0) {
    console.log('Nothing new — digest unchanged.');
    if (commit) {
      // Nothing was at risk; commit the seen-set timestamp refresh immediately.
      stageSeen(runDir, seen);
      commitSeen(runDir);
      runCtx.appendRunReport(runDir, { stage: 'poll-journals', result: 'no-new-papers', ...reportBase });
    }
    return;
  }

  if (!commit) {
    console.log('\n[DRY RUN] Pass --commit to write and push changes.');
    if (useScoring) console.log('[DRY RUN] --score flag detected but skipped in dry run.');
    return;
  }

  // Stage seen-set additions in run dir. Committed to data/seen-pmids.json
  // only after Supabase writes succeed — either by score-with-claude.js (when
  // --score is used and embedding succeeds) or by the fallback path below.
  stageSeen(runDir, seen);

  // ── Embedding + ranking (optional, --score flag) ──────────────────────────
  // Embedding + vector ranking only. LLM scoring is handled by
  // score-with-claude.js, which reads embedded-papers.json from the run dir
  // and commits the staged seen-set after Supabase upsert succeeds.
  let papersToAdd = newPapers;

  if (useScoring && newPapers.length > 0) {
    console.log(`\n── Embedding + Ranking ──────────────────`);
    try {
      const { topPapers, skipped } = await scorePapersModule.embedAndRank(newPapers);
      const embeddedPath = path.join(runDir, 'embedded-papers.json');
      fs.writeFileSync(embeddedPath, JSON.stringify(topPapers, null, 2));
      console.log(`\nEmbedding complete: ${newPapers.length} collected → ${topPapers.length} ranked by embedding`);
      // If the top-N cut binds, the cut papers are already in the staged
      // seen-set and will not return. Logged so the run report shows it.
      if (skipped.length) {
        console.error(`WARNING: embedding cut dropped ${skipped.length} candidates (topByEmbedding ${scorePapersModule.CONFIG.topByEmbedding})`);
      }
      console.log(`Wrote ${embeddedPath} — score-with-claude.js will handle Sonnet scoring.`);
      runCtx.appendRunReport(runDir, {
        stage: 'poll-journals',
        result: 'embedded',
        collected: newPapers.length,
        ranked: topPapers.length,
        embeddingTruncated: skipped.length,
        unscoreable: newPapers.length - topPapers.length - skipped.length,
        ...reportBase,
      });
      // Don't add to digest yet — score-with-claude.js will do that after scoring,
      // and will also commit the staged seen-set on Supabase success.
      papersToAdd = null;
    } catch (e) {
      console.error(`Embedding failed: ${e.message}`);
      console.log('Falling back to all collected papers (keyword scoring only).');
      papersToAdd = newPapers;
    }
  }

  // If scoring is active and embedding succeeded, score-with-claude.js handles
  // the rest including the seen-set commit.
  if (papersToAdd === null) {
    console.log('\nPapers collected and embedded. score-with-claude.js will complete scoring.');
    return;
  }

  if (papersToAdd.length === 0) {
    console.log('No papers selected for digest after scoring.');
    // No upsert needed; commit staged seen-set so we don't re-poll these next run.
    commitSeen(runDir);
    runCtx.appendRunReport(runDir, { stage: 'poll-journals', result: 'no-papers-to-add', ...reportBase });
    return;
  }

  // Fallback path: direct Supabase upsert (used when --score is not passed
  // or when embedding failed). Commit seen-set only after upsert succeeds.
  if (!supabase.isConfigured()) {
    console.error('[Supabase] Not configured — cannot write papers.');
    runCtx.appendRunReport(runDir, { stage: 'poll-journals', result: 'supabase-unconfigured', ...reportBase });
    process.exit(1);
  }
  await supabase.upsertPapers(papersToAdd);
  commitSeen(runDir);
  console.log(`\nWrote ${papersToAdd.length} papers to Supabase`);
  runCtx.appendRunReport(runDir, {
    stage: 'poll-journals',
    result: 'direct-upsert',
    upserted: papersToAdd.length,
    ...reportBase,
  });
}

module.exports = { parsePubMedXML, scoreRelevance, makePaperEntry, getBatchLabel, fetchBioRxiv, pubmedSearchUrl, PUBMED_SEARCHES, JOURNAL_SWEEPS, EXCLUDE_LIVESTOCK, TOPICS, PUBMED_RELDAYS };

// Gated on require.main so tests can import the parsers without triggering a poll.
if (require.main === module) {
  main().catch(err => { console.error(err); process.exit(1); });
}
