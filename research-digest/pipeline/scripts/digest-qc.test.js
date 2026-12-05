'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
// The QC reads the schedule's timezone at load time; pin it so the test does
// not depend on the machine running it.
process.env.DIGEST_TZ = 'America/Chicago';
delete process.env.DIGEST_RUN_WEEKDAY;
const { buildReport, summarizeRun, loadRunReport, mostRecentRunDay } = require('./digest-qc');

const NOW = new Date('2026-11-01T15:15:00Z');          // Sunday 09:15 in Chicago
const SUNDAY = '2026-11-01';

function paperRows(batch, n, createdAt, extra = {}) {
  return Array.from({ length: n }, (_, i) => ({
    paper_id: `${batch}-${i}`, batch, created_at: createdAt, journal: `J${i % 4}`,
    scoring_method: 'claude', sonnet_relevance: 5, sonnet_surprise: 3, ...extra,
  }));
}

const RUN_NO_GRANTS = {
  dir: '20261101T040001',
  events: [
    { stage: 'poll-journals', result: 'embedded' },
    { stage: 'score-with-claude', kind: 'papers', result: 'partial', seenCommitted: true },
    { stage: 'poll-grants', result: 'no-grants-to-add' },
  ],
};

function base(overrides = {}) {
  return {
    papers: paperRows(SUNDAY, 71, '2026-11-01T10:09:42Z'),
    grants: [{ grant_id: 'g', batch: '2026-09-27', created_at: '2026-09-27T09:16:20Z' }],
    totalPapers: 2029, totalGrants: 63,
    state: { totals: { papers: 1958, grants: 63 } },
    now: NOW, run: RUN_NO_GRANTS, ...overrides,
  };
}

test('mostRecentRunDay uses the configured timezone and weekday', () => {
  assert.equal(mostRecentRunDay(NOW), SUNDAY);
  assert.equal(mostRecentRunDay(new Date('2026-11-01T03:00:00Z')), '2026-10-25');  // still Saturday in Chicago
  assert.equal(mostRecentRunDay(new Date('2026-11-04T17:00:00Z')), SUNDAY);
  assert.equal(mostRecentRunDay(new Date('2026-11-01T03:00:00Z'), 'UTC'), SUNDAY);   // already Sunday in UTC
  assert.equal(mostRecentRunDay(NOW, 'America/Chicago', 3), '2026-10-28');           // Wednesday runs
});

test('a week with no new grants is Healthy, not Broken (the grant-age false alarm)', () => {
  const r = buildReport(base());
  assert.equal(r.status, 'Healthy');
  assert.match(r.text, /papers partial, grants no-grants-to-add/);
  assert.match(r.text, /71 new papers, 0 new grants/);
  assert.match(r.text, /2029 papers \(\+71\), 63 grants \(\+0\)/);
});

test('missing pipeline run is Broken', () => {
  const r = buildReport(base({ run: null }));
  assert.equal(r.status, 'Broken');
  assert.match(r.text, /no scheduled pipeline run for 2026-11-01/);
});

test('aborted stage or uncommitted seen-set is Broken', () => {
  const aborted = { dir: 'x', events: [...RUN_NO_GRANTS.events.slice(0, 2), { stage: 'poll-grants', result: 'abort' }] };
  assert.match(buildReport(base({ run: aborted })).text, /Broken: grant stage: abort/);
  const uncommitted = { dir: 'x', events: [{ stage: 'score-with-claude', kind: 'papers', result: 'success', seenCommitted: false }, RUN_NO_GRANTS.events[2]] };
  assert.match(buildReport(base({ run: uncommitted })).text, /paper stage: success, seen not committed/);
});

test('stale papers warn after 8 days and break after 10', () => {
  const stale = d => buildReport(base({ papers: paperRows('2026-10-18', 40, new Date(NOW - d * 864e5).toISOString()) }));
  assert.equal(stale(9).status, 'Warning');
  assert.equal(stale(11).status, 'Broken');
});

test('grants stored by the run but absent from Supabase is a Warning', () => {
  const run = { dir: 'x', events: [RUN_NO_GRANTS.events[1], { stage: 'score-with-claude', kind: 'grants', result: 'success', seenCommitted: true }] };
  const r = buildReport(base({ run }));
  assert.equal(r.status, 'Warning');
  assert.match(r.text, /run stored grants but no digest_grants rows carry batch 2026-11-01/);
});

test('no-grants-passed-threshold is ok and stores nothing', () => {
  const s = summarizeRun({ events: [{ stage: 'poll-grants', result: 'embedded' }, { stage: 'score-with-claude', kind: 'grants', result: 'no-grants-passed-threshold', seenCommitted: true }] });
  assert.deepEqual(s.grants, { result: 'no-grants-passed-threshold', ok: true, stored: false });
});

test('unscored batch and single-journal dominance warn', () => {
  const unscored = paperRows(SUNDAY, 20, '2026-11-01T10:00:00Z', { scoring_method: null, sonnet_relevance: null, sonnet_surprise: null });
  assert.match(buildReport(base({ papers: unscored })).text, /20\/20 of this week's papers have no scoring metadata/);
  const oneJournal = paperRows(SUNDAY, 10, '2026-11-01T10:00:00Z', { journal: 'Skeletal Muscle' });
  assert.match(buildReport(base({ papers: oneJournal })).text, /concentrated in one journal \(Skeletal Muscle: 10\/10\)/);
});

test('no previous state prints plain totals', () => {
  assert.match(buildReport(base({ state: null })).text, /- Totals: 2029 papers, 63 grants\.$/m);
});

test('loadRunReport picks the scheduled run for that Sunday and skips backfills', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'digest-qc-'));
  for (const d of ['20261025T040001', '20261101T040001', '20261101T153223-backfill']) {
    fs.mkdirSync(path.join(dir, d));
    fs.writeFileSync(path.join(dir, d, 'run-report.json'), JSON.stringify({ events: [{ stage: d }] }));
  }
  assert.equal(loadRunReport(dir, SUNDAY).dir, '20261101T040001');
  assert.equal(loadRunReport(dir, '2026-11-08'), null);
  fs.writeFileSync(path.join(dir, '20261101T040001', 'run-report.json'), '{bad');
  assert.equal(loadRunReport(dir, SUNDAY).events, null);
  fs.rmSync(dir, { recursive: true });
});
