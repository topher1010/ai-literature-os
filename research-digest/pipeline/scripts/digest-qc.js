#!/usr/bin/env node
/**
 * digest-qc.js: weekly research digest QC, run a few hours after the weekly run.
 *
 * Checks that the latest scheduled run landed in Supabase: the run report
 * exists, neither stage aborted or left its seen-set uncommitted, papers are
 * fresh, rows exist for this week's batch when the run says it stored them,
 * this week's papers carry scores, and intake is not concentrated in one
 * journal or sparse three weeks running. Prints a short plain-text report on
 * stdout; bin/digest-qc.sh delivers it and raises an alert on Warning/Broken.
 *
 * A week with no new grants is normal (most weeks none clears the threshold),
 * so grant freshness is judged from this run's grant stage, not from the age
 * of the newest grant row. An age rule reported Broken every week.
 *
 * Exit: 0 Healthy, 1 Warning, 2 Broken.
 * Usage: node scripts/digest-qc.js [--no-write-state]
 * Env:   SUPABASE_URL, SUPABASE_SERVICE_KEY
 *        DIGEST_TZ           timezone of the cron schedule (default: system timezone)
 *        DIGEST_RUN_WEEKDAY  day of the weekly run, 0 = Sunday (default 0)
 */

'use strict';

const fs = require('fs');
const path = require('path');

const PIPELINE_DIR = path.join(__dirname, '..');
const STATE_PATH = path.join(PIPELINE_DIR, 'data', 'digest-qc', 'last-check.json');
const RUNS_DIR = path.join(PIPELINE_DIR, 'runs');
const SCHEDULED_RUN = /^(\d{4})(\d{2})(\d{2})T\d{6}$/;   // backfill runs carry a suffix
const STAGE_FAILED = new Set(['abort', 'supabase-unconfigured']);
const STORED = new Set(['success', 'partial', 'direct-upsert']);   // score results that wrote rows
const EXIT = { Healthy: 0, Warning: 1, Broken: 2 };
const TZ = process.env.DIGEST_TZ || Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
const RUN_WEEKDAY = Number.isInteger(Number(process.env.DIGEST_RUN_WEEKDAY)) && process.env.DIGEST_RUN_WEEKDAY !== undefined
  ? ((Number(process.env.DIGEST_RUN_WEEKDAY) % 7) + 7) % 7 : 0;

function localDate(date, tz = TZ) {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit',
  }).format(date);
}

function localTimestamp(date, tz = TZ) {
  return new Intl.DateTimeFormat('en-US', {
    timeZone: tz, month: 'short', day: 'numeric',
    hour: 'numeric', minute: '2-digit', hour12: true, timeZoneName: 'short',
  }).format(date);
}

// The date (YYYY-MM-DD, in tz) of the most recent scheduled run day on or before now.
function mostRecentRunDay(now, tz = TZ, weekday = RUN_WEEKDAY) {
  const name = new Intl.DateTimeFormat('en-US', { timeZone: tz, weekday: 'short' }).format(now);
  const today = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 }[name] ?? 0;
  const delta = (today - weekday + 7) % 7;
  return localDate(new Date(now.getTime() - delta * 24 * 60 * 60 * 1000), tz);
}

function topEntry(rows, key) {
  const counts = new Map();
  for (const row of rows) {
    const value = row[key] ?? '__null__';
    counts.set(value, (counts.get(value) || 0) + 1);
  }
  return [...counts.entries()].sort((a, b) => b[1] - a[1])[0] || null;
}

// The scheduled run for `sunday` (the run day, YYYY-MM-DD), as { dir, events }, or null.
function loadRunReport(runsDir, sunday) {
  let dirs;
  try {
    dirs = fs.readdirSync(runsDir);
  } catch {
    return null;
  }
  const dir = dirs
    .filter(d => { const m = SCHEDULED_RUN.exec(d); return m && `${m[1]}-${m[2]}-${m[3]}` === sunday; })
    .sort()
    .pop();
  if (!dir) return null;
  try {
    const report = JSON.parse(fs.readFileSync(path.join(runsDir, dir, 'run-report.json'), 'utf8'));
    return { dir, events: Array.isArray(report.events) ? report.events : [] };
  } catch {
    return { dir, events: null };
  }
}

// What the pipeline run says about each half: { papers, grants }, each
// { result, ok, stored } where stored means rows should be in Supabase.
function summarizeRun(run) {
  const events = run?.events || [];
  const find = (stage, kind) => [...events].reverse().find(e => e.stage === stage && (kind == null || e.kind === kind));
  const half = (pollStage, kind) => {
    const score = find('score-with-claude', kind);
    const poll = find(pollStage);
    const last = score || poll;
    if (!last) return { result: 'missing', ok: false, stored: false };
    if (STAGE_FAILED.has(last.result)) return { result: last.result, ok: false, stored: false };
    if (score && score.seenCommitted === false) return { result: `${score.result}, seen not committed`, ok: false, stored: false };
    return { result: last.result, ok: true, stored: Boolean(score && STORED.has(score.result)) };
  };
  return { papers: half('poll-journals', 'papers'), grants: half('poll-grants', 'grants') };
}

function buildReport({ papers, grants, totalPapers, totalGrants, state, now, run }) {
  const sunday = mostRecentRunDay(now);
  const lines = [];
  const broken = [];
  const warnings = [];

  // Pipeline run.
  if (!run) {
    broken.push(`no scheduled pipeline run for ${sunday}`);
  } else if (!run.events) {
    broken.push(`run-report.json unreadable in runs/${run.dir}`);
  }
  const stages = run?.events ? summarizeRun(run) : null;
  if (stages && !stages.papers.ok) broken.push(`paper stage: ${stages.papers.result}`);
  if (stages && !stages.grants.ok) broken.push(`grant stage: ${stages.grants.result}`);

  // Papers in Supabase.
  const newestPaper = papers[0] || null;
  const newestPaperAt = newestPaper ? new Date(newestPaper.created_at) : null;
  const paperAgeDays = newestPaperAt ? (now - newestPaperAt) / 864e5 : Infinity;
  const weekPapers = papers.filter(r => r.batch === sunday);
  const weekGrants = grants.filter(r => r.batch === sunday);
  if (!newestPaper) broken.push('digest_papers is empty');
  else if (paperAgeDays > 10) broken.push(`newest paper is ${paperAgeDays.toFixed(1)} days old`);
  else if (paperAgeDays > 8) warnings.push(`newest paper is ${paperAgeDays.toFixed(1)} days old`);
  if (stages?.papers.stored && weekPapers.length === 0) warnings.push(`run stored papers but no digest_papers rows carry batch ${sunday}`);
  if (stages?.grants.stored && weekGrants.length === 0) warnings.push(`run stored grants but no digest_grants rows carry batch ${sunday}`);

  // Scoring landed on this week's rows.
  const unscored = rows => rows.filter(r => r.scoring_method == null && r.sonnet_relevance == null && r.sonnet_surprise == null).length;
  const unscoredPapers = unscored(weekPapers);
  if (weekPapers.length > 0 && unscoredPapers / weekPapers.length >= 0.95) {
    warnings.push(`${unscoredPapers}/${weekPapers.length} of this week's papers have no scoring metadata`);
  }

  const batches = [...new Set(papers.map(r => r.batch))].slice(0, 3)
    .map(batch => ({ batch, count: papers.filter(r => r.batch === batch).length }));
  if (batches.length === 3 && batches.every(b => b.count < 5)) {
    warnings.push(`last 3 paper batches were sparse (${batches.map(b => `${b.batch}: ${b.count}`).join(', ')}); check query filters or PubMed lag`);
  }
  const topJournal = topEntry(weekPapers, 'journal');
  if (topJournal && weekPapers.length >= 5 && topJournal[1] / weekPapers.length >= 0.6) {
    warnings.push(`paper intake concentrated in one journal (${topJournal[0]}: ${topJournal[1]}/${weekPapers.length})`);
  }

  const status = { label: broken.length ? 'Broken' : warnings.length ? 'Warning' : 'Healthy' };

  lines.push(`Research digest QC: ${sunday} (${status.label})`);
  if (run?.events && stages) {
    lines.push(`- Pipeline run ${run.dir}: papers ${stages.papers.result}, grants ${stages.grants.result}.`);
  }
  if (newestPaperAt) {
    lines.push(`- Newest paper: ${localTimestamp(newestPaperAt)} (batch ${newestPaper.batch}).`);
  }
  lines.push(`- This week: ${weekPapers.length} new papers, ${weekGrants.length} new grants.`);
  const prev = state?.totals;
  if (prev && Number.isFinite(prev.papers) && Number.isFinite(prev.grants)) {
    const sign = n => (n >= 0 ? `+${n}` : `${n}`);
    lines.push(`- Totals: ${totalPapers} papers (${sign(totalPapers - prev.papers)}), ${totalGrants} grants (${sign(totalGrants - prev.grants)}) vs last check.`);
  } else {
    lines.push(`- Totals: ${totalPapers} papers, ${totalGrants} grants.`);
  }
  for (const b of broken) lines.push(`- Broken: ${b}.`);
  for (const w of warnings) lines.push(`- Flag: ${w}.`);

  const nextState = {
    checkedAt: now.toISOString(),
    expectedSundayBatch: sunday,
    newestBatch: { papers: newestPaper?.batch || null, grants: grants[0]?.batch || null },
    totals: { papers: totalPapers, grants: totalGrants },
  };
  return { status: status.label, text: lines.join('\n'), nextState };
}

async function fetchJson(baseUrl, apiKey, requestPath, extraHeaders = {}) {
  const response = await fetch(baseUrl + requestPath, {
    headers: { apikey: apiKey, Authorization: `Bearer ${apiKey}`, ...extraHeaders },
  });
  const text = await response.text();
  let data;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  return { ok: response.ok, status: response.status, data, contentRange: response.headers.get('content-range') };
}

async function fetchCount(baseUrl, apiKey, table, idField) {
  const result = await fetchJson(baseUrl, apiKey, `/${table}?select=${idField}&limit=1`, { Prefer: 'count=exact', Range: '0-0' });
  if (!result.ok) throw new Error(`${table} count query failed (${result.status}): ${JSON.stringify(result.data)}`);
  const total = Number((result.contentRange || '').split('/')[1]);
  return Number.isFinite(total) ? total : null;
}

// Newest rows first. PostgREST caps one request at 1000 rows, so page by 500.
async function fetchRows(baseUrl, apiKey, table, select, maxRows) {
  const rows = [];
  for (let offset = 0; offset < maxRows; offset += 500) {
    const result = await fetchJson(baseUrl, apiKey,
      `/${table}?select=${encodeURIComponent(select)}&order=created_at.desc&limit=500&offset=${offset}`);
    if (!result.ok) throw new Error(`${table} query failed (${result.status}): ${JSON.stringify(result.data)}`);
    rows.push(...result.data);
    if (result.data.length < 500) break;
  }
  return rows;
}

async function main() {
  const writeState = !process.argv.includes('--no-write-state');
  const { SUPABASE_URL, SUPABASE_SERVICE_KEY } = process.env;
  if (!SUPABASE_URL || !SUPABASE_SERVICE_KEY) {
    console.log('Research digest QC: Broken\n- SUPABASE_URL or SUPABASE_SERVICE_KEY is not set.');
    return EXIT.Broken;
  }
  const baseUrl = SUPABASE_URL + '/rest/v1';
  let papers, grants, totalPapers, totalGrants;
  try {
    // Two thousand newest rows covers several weeks of batches, which is all the checks look at.
    [papers, grants, totalPapers, totalGrants] = await Promise.all([
      fetchRows(baseUrl, SUPABASE_SERVICE_KEY, 'digest_papers', 'paper_id,batch,created_at,journal,scoring_method,sonnet_relevance,sonnet_surprise', 2000),
      fetchRows(baseUrl, SUPABASE_SERVICE_KEY, 'digest_grants', 'grant_id,batch,created_at', 500),
      fetchCount(baseUrl, SUPABASE_SERVICE_KEY, 'digest_papers', 'paper_id'),
      fetchCount(baseUrl, SUPABASE_SERVICE_KEY, 'digest_grants', 'grant_id'),
    ]);
  } catch (error) {
    console.log(`Research digest QC: Broken\n- Supabase query failed: ${error.message}`);
    return EXIT.Broken;
  }

  let state = null;
  try {
    state = JSON.parse(fs.readFileSync(STATE_PATH, 'utf8'));
  } catch {}
  const now = new Date();
  const report = buildReport({
    papers, grants, totalPapers, totalGrants, state, now,
    run: loadRunReport(RUNS_DIR, mostRecentRunDay(now)),
  });
  if (writeState) {
    fs.mkdirSync(path.dirname(STATE_PATH), { recursive: true });
    fs.writeFileSync(STATE_PATH, JSON.stringify(report.nextState, null, 2) + '\n');
  }
  console.log(report.text);
  return EXIT[report.status];
}

if (require.main === module) {
  main().then(code => process.exit(code), error => {
    console.log(`Research digest QC: Broken\n- Unexpected QC error: ${error.message}`);
    process.exit(EXIT.Broken);
  });
}

module.exports = { buildReport, summarizeRun, loadRunReport, mostRecentRunDay };
