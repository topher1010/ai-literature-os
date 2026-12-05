// Tests for interest-drift.js. Pure decision
// functions plus one full month through runMonth with a fake IO layer. No
// network, no LLM, no files outside a temp dir.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');

const d = require('./interest-drift');
const topics = require('./topics');
// Frozen 11-topic example config (tests/fixtures/topics-golden.json). Tests
// read this, never your config/topics.json, so applying a topic does not
// change what they assert.
const GOLDEN_TOPICS = path.join(__dirname, '..', 'tests', 'fixtures', 'topics-golden.json');

const NOW = new Date('2026-11-01T09:00:00-05:00');   // Sunday
const scoreEvent = (result) => ({ events: [{ stage: 'poll-journals', result: 'embedded' }, { stage: 'score-with-claude', kind: 'papers', result }] });

// ── Eligibility ──────────────────────────────────────────────────────────────

test('weeklyRunFinished: terminal papers results and no-new-papers count; an unfinished run does not', () => {
  for (const r of ['success', 'partial', 'abort', 'nothing-to-score']) assert.equal(d.weeklyRunFinished(scoreEvent(r)), true, r);
  assert.equal(d.weeklyRunFinished({ events: [{ stage: 'poll-journals', result: 'no-new-papers' }] }), true);
  assert.equal(d.weeklyRunFinished({ events: [{ stage: 'poll-journals', result: 'embedded' }] }), false);
  assert.equal(d.weeklyRunFinished(null), false);
});

test('eligibility: late weekly completion is ineligible now and eligible next Sunday; completed month skips; abandoned start retries', () => {
  const runs = { months: {} };
  assert.deepEqual(d.decideEligibility({ runsState: runs, todayReport: { events: [{ stage: 'poll-journals', result: 'embedded' }] }, now: NOW }),
    { eligible: false, reason: 'weekly-not-finished', month: '2026-11' });
  const nextSunday = new Date('2026-11-08T09:00:00-05:00');
  assert.equal(d.decideEligibility({ runsState: runs, todayReport: scoreEvent('success'), now: nextSunday }).eligible, true);
  const done = { months: { '2026-11': { status: 'completed' } } };
  assert.equal(d.decideEligibility({ runsState: done, todayReport: scoreEvent('success'), now: nextSunday }).reason, 'month-completed');
  assert.equal(d.decideEligibility({ runsState: done, todayReport: scoreEvent('success'), now: nextSunday, force: true }).eligible, true);
  const inProgress = { months: { '2026-11': { status: 'started', startedAt: new Date(NOW - 3600e3).toISOString() } } };
  assert.equal(d.decideEligibility({ runsState: inProgress, todayReport: scoreEvent('success'), now: NOW }).reason, 'in-progress');
  const abandoned = { months: { '2026-11': { status: 'started', startedAt: new Date(NOW - 7 * 3600e3).toISOString() } } };
  assert.deepEqual(d.decideEligibility({ runsState: abandoned, todayReport: scoreEvent('success'), now: NOW }), { eligible: true, reason: 'retry-abandoned', month: '2026-11' });
  assert.equal(d.decideEligibility({ runsState: runs, todayReport: { events: [{ stage: 'poll-journals', result: 'no-new-papers' }] }, now: NOW }).eligible, true, 'empty weekly run counts as finished');
});

test('findTodayReport picks today\'s newest weekly run and ignores suffixed dirs', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'drift-runs-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const mk = (name, report) => { fs.mkdirSync(path.join(dir, name)); fs.writeFileSync(path.join(dir, name, 'run-report.json'), JSON.stringify(report)); };
  mk('20261025T040001', scoreEvent('success'));
  mk('20261101T040001', scoreEvent('partial'));
  mk('20261101T153223-backfill', scoreEvent('success'));
  const r = d.findTodayReport(dir, NOW);
  assert.equal(r.dir, '20261101T040001');
  assert.equal(d.findTodayReport(dir, new Date('2026-11-02T09:00:00-05:00')), null);
});

// ── Cohort and coverage ──────────────────────────────────────────────────────

const SIDECAR = {
  '1': { pmid: '1', doi: '10.1/a', file: 'a.md', added: '2026-10-20', via: 'manual', basis: 'intake' },
  '2': { pmid: '2', doi: null, file: 'b.md', added: '2026-09-01', via: 'unknown', basis: 'git-add' },
  '3': { pmid: '3', doi: '10.1/saved', file: 'c.md', added: '2026-10-25', via: 'manual', basis: 'intake' },
  '4': { pmid: '4', doi: null, file: 'd.md', added: '2026-10-28', via: 'digest-save', basis: 'intake' },
  '5': { pmid: '5', doi: null, file: 'e.md', added: '2026-06-01', via: 'manual', basis: 'intake' },   // 153 days: in 180, out of 90
  'doi:10.1101/x': { pmid: null, doi: '10.1101/x', file: 'f.md', added: '2026-10-29', via: 'manual', basis: 'intake' },
  '6': { pmid: '6', doi: null, file: 'g.md', added: null, via: 'unknown', basis: 'unknown' },
};

test('cohort(windowDays): window, via filter, digest-save exclusion by PMID or DOI, PMID/DOI split', () => {
  const saved = d.savedIdentity([{ paper_id: '3', pmid: '3', doi: null }, { paper_id: '10.1/other', pmid: null, doi: 'https://doi.org/10.1/OTHER' }]);
  assert.ok(saved.dois.has('10.1/other'));
  const c90 = d.cohort(SIDECAR, 90, NOW, saved);
  assert.deepEqual(c90.pmidBearing.map(p => p.pmid), ['1', '2']);
  assert.deepEqual(c90.doiOnly.map(p => p.doi), ['10.1101/x']);
  assert.deepEqual(c90.digestSaves.map(p => p.pmid), ['3']);
  const c180 = d.cohort(SIDECAR, 180, NOW, saved);
  assert.deepEqual(c180.pmidBearing.map(p => p.pmid).sort(), ['1', '2', '5']);
});

test('coverageSearches includes active and fading topics, sweeps, and declined/pending draft searches (not expired snoozes)', () => {
  const doc = topics.loadCanonical(GOLDEN_TOPICS);
  doc.topics.find(t => t.id === 'wearable-activity').status = 'fading';
  doc.topics.find(t => t.id === 'inflammaging').status = 'retired';
  const rows = [
    { id: 'r1', kind: 'add', status: 'never', draft: { searches: [{ label: 'Never search', term: 'never[tiab]' }] } },
    { id: 'r2', kind: 'add', status: 'snoozed', snooze_until: '2026-12-01T00:00:00Z', draft: { searches: [{ label: 'Snoozed', term: 'sn[tiab]' }] } },
    { id: 'r3', kind: 'add', status: 'snoozed', snooze_until: '2026-10-01T00:00:00Z', draft: { searches: [{ label: 'Expired snooze', term: 'ex[tiab]' }] } },
    { id: 'r4', kind: 'add', status: 'applied', draft: { searches: [{ label: 'Applied', term: 'ap[tiab]' }] } },
    { id: 'r5', kind: 'fade', status: 'pending', draft: { searches: [{ label: 'Fade draft', term: 'f[tiab]' }] } },
  ];
  const s = d.coverageSearches(doc, [{ label: 'JCSM', journal: '"J Cachexia Sarcopenia Muscle"[ta]' }], rows, NOW);
  const labels = s.map(x => x.label);
  assert.ok(labels.includes('PubMed: Accelerometry in older adults'), 'fading searches keep running');
  assert.ok(!labels.includes('PubMed: Inflammaging and muscle'), 'retired searches are out');
  assert.ok(labels.includes('Journal: JCSM'));
  assert.ok(labels.includes('Draft (never): Never search'));
  assert.ok(labels.includes('Draft (snoozed): Snoozed'));
  assert.ok(!labels.includes('Draft (snoozed): Expired snooze'));
  assert.ok(!labels.includes('Draft (applied): Applied'), 'applied drafts are real searches already');
  assert.ok(!labels.includes('Draft (pending): Fade draft'));
});

test('classifyCoverage: covered, uncovered, unknown on error (never uncovered)', async () => {
  const searches = [{ label: 'A', term: 'a' }, { label: 'B', term: 'b' }];
  const es = async (term, pmids) => {
    if (term === 'a') return pmids.filter(p => p === '1');
    if (term === 'b') throw new Error('timeout');
    return [];
  };
  const r = await d.classifyCoverage(['1', '2'], searches, es);
  assert.deepEqual(r.get('1'), { status: 'covered', matches: ['A'] });
  assert.equal(r.get('2').status, 'unknown');
  const ok = await d.classifyCoverage(['1', '2'], [searches[0]], es);
  assert.equal(ok.get('2').status, 'uncovered');
});

// ── Grouping and suppression ─────────────────────────────────────────────────

test('parseClusters reads _topic-*.md, skips bridges, keeps PMIDs', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'nav-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  fs.writeFileSync(path.join(dir, '_topic-balance-training.md'), '# Topic: Balance Training\nGenerated: x | Papers: 3\n\n**P1**\n  PMID 11 | a\n**P2**\n  PMID 12 | b\n**P3**\n  PMID 13 | c\n');
  fs.writeFileSync(path.join(dir, '_topic-bridges.md'), '# Bridge Papers: Cross-Topic Connectors\n  PMID 11 | PMID 99\n');
  fs.writeFileSync(path.join(dir, '_topic-cache.json'), '{}');
  const c = d.parseClusters(dir);
  assert.deepEqual([...c.keys()], ['Balance Training']);
  assert.deepEqual([...c.get('Balance Training').pmids].sort(), ['11', '12', '13']);
});

test('groupByClusters: 3 or more uncovered papers in a cluster trigger; papers counted once; below-trigger and unclustered reported', () => {
  const clusters = new Map([
    ['Big', { file: 'b', pmids: new Set(['1', '2', '3', '4']) }],
    ['Overlap', { file: 'o', pmids: new Set(['3', '4', '5']) }],     // only 5 left after Big takes 3 and 4
    ['Small', { file: 's', pmids: new Set(['6', '7']) }],
  ]);
  const g = d.groupByClusters(['1', '2', '3', '4', '5', '6', '7', '8'], clusters);
  assert.deepEqual(g.candidates.map(c => [c.theme, c.pmids]), [['Big', ['1', '2', '3', '4']]]);
  assert.deepEqual(g.clusteredButBelow.sort(), ['5', '6', '7']);
  assert.deepEqual(g.unclustered, ['8']);
  assert.deepEqual(d.groupByClusters(['1', '2'], clusters).candidates, []);
});

test('suppressByOverlap: 2 or more shared trigger PMIDs with a pending/accepted/snoozed/never/applied row suppress; expired snooze does not', () => {
  const cands = [{ theme: 'X', pmids: ['1', '2', '3'] }, { theme: 'Y', pmids: ['7', '8', '9'] }, { theme: 'Z', pmids: ['1', '20', '21'] }];
  const rows = [
    { id: 'n', kind: 'add', status: 'never', trigger_pmids: ['1', '2', '50'] },
    { id: 'e', kind: 'add', status: 'snoozed', snooze_until: '2026-01-01T00:00:00Z', trigger_pmids: ['7', '8'] },
    { id: 'x', kind: 'add', status: 'expired', trigger_pmids: ['20', '21'] },
  ];
  const r = d.suppressByOverlap(cands, rows, NOW);
  assert.deepEqual(r.kept.map(c => c.theme), ['Y', 'Z']);
  assert.equal(r.dropped[0].suppressedBy.id, 'n');
});

test('monthCounts counts rows created in the calendar month across re-runs', () => {
  const rows = [
    { kind: 'add', created_at: '2026-11-01T10:00:00Z' }, { kind: 'add', created_at: '2026-11-08T10:00:00Z' },
    { kind: 'fade', created_at: '2026-11-01T10:00:00Z' }, { kind: 'add', created_at: '2026-10-05T10:00:00Z' },
  ];
  assert.deepEqual(d.monthCounts(rows, '2026-11'), { adds: 2, fades: 1 });
});

// ── Fading ───────────────────────────────────────────────────────────────────

const TOPIC = { id: 't', label: 'T', status: 'active', promptLine: 'p', searches: [{ label: 'S', term: 's', order: 1 }], added: '2026-01-01', origin: 'seed', history: [] };

test('fadeWindow starts at the latest of 180 days ago, the topic added date and the last Keep', () => {
  assert.equal(d.fadeWindow(TOPIC, [], NOW).start, '2026-05-05');
  assert.equal(d.fadeWindow({ ...TOPIC, added: '2026-08-01' }, [], NOW).start, '2026-08-01');
  const keep = [{ kind: 'fade', topic_id: 't', status: 'snoozed', decided_at: '2026-09-15T12:00:00Z' }];
  assert.equal(d.fadeWindow(TOPIC, keep, NOW).start, '2026-09-15');
});

test('fadeDecision: exemptions, suppression, saves, and the 120-day manual add that prevents a fade', () => {
  const window = { start: '2026-05-05', days: 180 };
  const base = { topic: TOPIC, rows: [], now: NOW, window, exposureCount: 12, exposureUnknown: false, savedAmong: 0, manualMatches: 0 };
  assert.equal(d.fadeDecision(base).fade, true);
  assert.match(d.fadeDecision({ ...base, topic: { ...TOPIC, searches: [] } }).reason, /no searches/);
  assert.match(d.fadeDecision({ ...base, window: { start: '2026-08-01', days: 92 } }).reason, /not-measurable: window/);
  assert.match(d.fadeDecision({ ...base, exposureCount: 9 }).reason, /9 reviewed exposures/);
  assert.match(d.fadeDecision({ ...base, exposureUnknown: true }).reason, /esearch error/);
  assert.match(d.fadeDecision({ ...base, savedAmong: 1 }).reason, /saved/);
  assert.match(d.fadeDecision({ ...base, manualMatches: 1 }).reason, /manual add/, 'a manual add 120 days old inside the 180-day window prevents the fade');
  assert.match(d.fadeDecision({ ...base, rows: [{ kind: 'fade', topic_id: 't', status: 'never' }] }).reason, /suppressed: existing fade row never/);
  assert.equal(d.fadeDecision({ ...base, rows: [{ kind: 'fade', topic_id: 't', status: 'snoozed', snooze_until: '2026-06-01T00:00:00Z' }] }).fade, true, 'expired Keep no longer suppresses');
});

test('batchDate handles date labels, ISO weeks and added_date', () => {
  assert.equal(d.batchDate({ batch: '2026-10-25' }), '2026-10-25');
  assert.equal(d.batchDate({ batch: '2026-W13' }), '2026-03-23');
  assert.equal(d.batchDate({ batch: 'legacy', added_date: '2026-04-05T09:00:00Z' }), '2026-04-05');
  assert.equal(d.batchDate({ batch: 'legacy' }), null);
});

// ── Rows ─────────────────────────────────────────────────────────────────────

test('row builders: op_id is env-scoped; draft_hash is the canonical draft; fade carries the target topic hash', () => {
  const doc = topics.loadCanonical(GOLDEN_TOPICS);
  const draft = { label: 'L', promptLine: 'P', searches: [{ label: 'S', term: 't' }], calibration: [] };
  const row = d.buildAddRow({ env: 'test', month: '2026-11', draft, themeKey: 'l', doc, triggerPmids: ['1', '2', '3'], evidence: { x: 1 } });
  assert.equal(row.op_id, 'test:2026-11:add:l');
  assert.equal(row.base_config_version, topics.contentHash(doc));
  assert.equal(row.draft_hash, require('crypto').createHash('sha256').update(topics.canonicalJSON({ label: 'L', promptLine: 'P', searches: [{ label: 'S', term: 't' }] })).digest('hex'));
  assert.equal(row.status, 'pending');
  const topic = doc.topics.find(t => t.id === 'wearable-activity');
  const frow = d.buildFadeRow({ env: 'production', month: '2026-11', topic, doc, triggerPmids: ['9'], evidence: {} });
  assert.equal(frow.op_id, 'production:2026-11:fade:wearable-activity');
  assert.equal(frow.target_topic_hash, topics.topicHash(topic));
  assert.equal(frow.topic_id, 'wearable-activity');
});

test('validateDraft normalizes and de-duplicates a Sonnet draft; rejects shapes without a prompt line or search', () => {
  const doc = topics.loadCanonical(GOLDEN_TOPICS);
  const v = d.validateDraft({ label: ' Tendon aging ', themeKey: 'Tendon Aging!', promptLine: '- Line.', searches: [{ label: 'Sarcopenia', term: 'x[tiab]' }], calibration: ['bad', '"T" -> Relevance: 6.0, Surprise: 3.0'] }, doc);
  assert.equal(v.id, 'tendon-aging');
  assert.equal(v.promptLine, 'Line.', 'leading bullet stripped');
  assert.equal(v.searches[0].label, 'Sarcopenia (drift)', 'collides with an existing label, renamed');
  assert.deepEqual(v.calibration, ['"T" -> Relevance: 6.0, Surprise: 3.0']);
  assert.throws(() => d.validateDraft({ label: 'x', searches: [{ label: 'a', term: 'b' }] }, doc), /promptLine/);
  assert.throws(() => d.validateDraft({ label: 'x', promptLine: 'p', searches: [] }, doc), /searches/);
  assert.deepEqual(d.extractJsonValue('Here:\n```json\n{"a": 1}\n```'), { a: 1 });
  assert.deepEqual(d.extractJsonValue('[{"theme":"t","pmids":["1"]}] trailing'), [{ theme: 't', pmids: ['1'] }]);
});

// ── A whole month with a fake IO ─────────────────────────────────────────────

function fakeIO({ sidecar, rows = [], clusters, esearch, now = NOW, claude, check, digest = [], dismissed = [], saved = [], todayReport = scoreEvent('success'), driftRuns = { months: {} } }) {
  const written = { driftRuns: [], inserted: [], expired: [], tasks: [], checks: [] };
  const state = { driftRuns: JSON.parse(JSON.stringify(driftRuns)) };
  const io = {
    now: () => now,
    readJson: (f, dflt) => f === d.PATHS.driftRuns ? JSON.parse(JSON.stringify(state.driftRuns)) : dflt,
    writeJsonAtomic: (f, obj) => { written.driftRuns.push(JSON.parse(JSON.stringify(obj))); state.driftRuns = obj; },
    todayReport: () => ({ dir: '20261101T040001', report: todayReport }),
    repairSidecar: (dry) => ({ dry_run: dry, planned: {} }),
    loadSidecar: () => sidecar,
    loadClusters: () => clusters || new Map(),
    loadTopics: () => topics.loadCanonical(GOLDEN_TOPICS),
    sweeps: () => [{ label: 'JCSM', journal: '"J Cachexia Sarcopenia Muscle"[ta]' }],
    supabase: {
      saved: async () => saved, digest: async () => digest, dismissed: async () => dismissed,
      suggestions: async () => rows,
      insertIgnore: async (row) => { written.inserted.push(row); return { ...row, id: `id-${written.inserted.length}`, created_at: now.toISOString() }; },
      expire: async (row) => { written.expired.push(row.id); },
    },
    esearchUids: esearch || (async () => []),
    efetchTitles: async (pmids) => new Map(pmids.map(p => [p, { pmid: p, title: `Title ${p}`, abstract: `Abstract ${p}` }])),
    callClaude: claude || (() => { throw new Error('no claude in test'); }),
    runCheck: check || (async ({ draft, known }) => ({ errors: [], warnings: [], coverage: { covered: known, uncovered: [], unknown: [] }, volume: { weeklyRate: 12 }, population: known, weeks: 26, scoring: { llmCostUsd: 0.2, random: { summary: {} }, anchors: { summary: {} } }, intake: { projected: 300 } })),
    addTask: (name) => { written.tasks.push(name); return 'ok'; },
    writeCheck: (check, key) => { written.checks.push(key); return `fake-${key}.json`; },
    log: () => {},
  };
  return { io, written };
}

const threeUncovered = Object.fromEntries(['101', '102', '103'].map(p => [p, { pmid: p, doi: null, file: `${p}.md`, added: '2026-10-15', via: 'manual', basis: 'intake' }]));
const aiCluster = new Map([['Balance Training and Falls', { file: '_topic-balance.md', pmids: new Set(['101', '102', '103']) }]]);

test('runMonth: a month with nothing to say writes only the drift-runs entry and asks nothing', async () => {
  const { io, written } = fakeIO({ sidecar: { '7': { pmid: '7', doi: null, file: 'x.md', added: '2026-10-15', via: 'manual', basis: 'intake' } }, esearch: async () => ['7'] });
  const r = await d.runMonth({ io, env: 'test', dryRun: false });
  assert.equal(r.suggestions.length, 0);
  assert.equal(r.cohort.covered, 1);
  assert.deepEqual(written.inserted, []);
  assert.deepEqual(written.tasks, []);
  assert.equal(written.driftRuns.at(-1).months['2026-11'].status, 'completed');
  assert.equal(written.driftRuns.at(-1).months['2026-11'].suggestions, 0);
  assert.equal(written.driftRuns[0].months['2026-11'].status, 'started');
});

test('runMonth: not eligible (weekly still running) does nothing at all; a dry run proceeds and writes nothing', async () => {
  const unfinished = { events: [{ stage: 'poll-journals', result: 'embedded' }] };
  const a = fakeIO({ sidecar: threeUncovered, clusters: aiCluster, todayReport: unfinished });
  const r = await d.runMonth({ io: a.io, env: 'test', dryRun: false });
  assert.equal(r.eligibility.reason, 'weekly-not-finished');
  assert.equal(a.written.driftRuns.length, 0);
  assert.equal(r.cohort, undefined);
  const b = fakeIO({ sidecar: threeUncovered, clusters: aiCluster, todayReport: unfinished, claude: () => ({ text: JSON.stringify({ label: 'Balance training', themeKey: 'balance-training', promptLine: 'Balance training and fall prevention; fall incidence surveys LOW.', searches: [{ label: 'Balance training', term: '"balance training"[tiab]' }], calibration: [] }), models: ['sonnet'], costUsd: 0.1 }) });
  const dr = await d.runMonth({ io: b.io, env: 'test', dryRun: true });
  assert.equal(dr.suggestions.length, 1);
  assert.equal(dr.suggestions[0].dryRun, true);
  assert.equal(dr.suggestions[0].op_id, 'test:2026-11:add:balance-training');
  assert.deepEqual(b.written.inserted, []);
  assert.deepEqual(b.written.driftRuns, []);
  assert.deepEqual(b.written.expired, []);
});

test('runMonth: three uncovered adds in one cluster -> one drafted, checked and published add row with env-scoped op_id', async () => {
  const claude = () => ({ text: '```json\n' + JSON.stringify({ label: 'Balance training', themeKey: 'balance-training', promptLine: 'Balance training and fall prevention in older adults; fall incidence surveys are LOW.', searches: [{ label: 'Balance training and falls', term: '("balance training"[tiab] OR "fall prevention"[tiab]) AND (older[tiab] OR aging[tiab])' }], calibration: ['"Perturbation training cuts falls in older adults" -> Relevance: 6.0, Surprise: 7.0'] }) + '\n```', models: ['claude-sonnet-5-5'], costUsd: 0.1 });
  const { io, written } = fakeIO({ sidecar: threeUncovered, clusters: aiCluster, claude });
  const r = await d.runMonth({ io, env: 'production', dryRun: false });
  assert.deepEqual(r.cohort.uncovered, ['101', '102', '103']);
  assert.equal(r.candidates.length, 1);
  assert.equal(written.inserted.length, 1);
  const row = written.inserted[0];
  assert.equal(row.op_id, 'production:2026-11:add:balance-training');
  assert.equal(row.env, 'production');
  assert.deepEqual(row.trigger_pmids, ['101', '102', '103']);
  assert.equal(row.draft.searches[0].label, 'Balance training and falls');
  assert.equal(row.evidence.weeklyVolume, 12);
  assert.equal(r.llmCalls, 1, 'one drafting call; the fake check reports no scoring calls');
  assert.equal(written.driftRuns.at(-1).months['2026-11'].suggestions, 1);
});

test('runMonth: a draft with a warning or weak coverage is not published; Never-declined searches cover new papers', async () => {
  const claude = () => ({ text: JSON.stringify({ label: 'X', themeKey: 'x', promptLine: 'p', searches: [{ label: 'X search', term: 'x[tiab]' }] }), models: [], costUsd: 0 });
  const warn = async ({ known }) => ({ errors: [], warnings: [{ code: 'volume-high', message: 'm' }], coverage: { covered: known, uncovered: [], unknown: [] }, volume: { weeklyRate: 150 }, population: [], weeks: 26, scoring: {}, intake: {} });
  const a = fakeIO({ sidecar: threeUncovered, clusters: aiCluster, claude, check: warn });
  const r1 = await d.runMonth({ io: a.io, env: 'test', dryRun: false });
  assert.equal(r1.drafts[0].eligible, false);
  assert.deepEqual(a.written.inserted, []);
  // A prior Never row whose draft search matches these papers makes them covered, so no candidate forms.
  const never = [{ id: 'n1', kind: 'add', status: 'never', draft: { searches: [{ label: 'Old never', term: 'never[tiab]' }] }, trigger_pmids: ['900'], created_at: '2026-09-01T00:00:00Z' }];
  const es = async (term, pmids) => term === 'never[tiab]' ? pmids : [];
  const b = fakeIO({ sidecar: threeUncovered, clusters: aiCluster, rows: never, esearch: es, claude });
  const r2 = await d.runMonth({ io: b.io, env: 'test', dryRun: false });
  assert.equal(r2.cohort.uncovered.length, 0);
  assert.deepEqual(r2.cohort.coveredBy['101'], ['Draft (never): Old never']);
  assert.deepEqual(b.written.inserted, []);
});

test('runMonth: caps count across re-runs and a resumed month re-inserts the same op_id through insert-ignore', async () => {
  const claude = () => ({ text: JSON.stringify({ label: 'X', themeKey: 'x', promptLine: 'p', searches: [{ label: 'X search', term: 'x[tiab]' }] }), models: [], costUsd: 0 });
  const twoAdds = [
    { id: 'a1', kind: 'add', status: 'pending', created_at: '2026-11-01T10:00:00Z', trigger_pmids: ['500'], draft: { searches: [] } },
    { id: 'a2', kind: 'add', status: 'pending', created_at: '2026-11-01T10:00:00Z', trigger_pmids: ['501'], draft: { searches: [] } },
  ];
  const a = fakeIO({ sidecar: threeUncovered, clusters: aiCluster, rows: twoAdds, claude });
  const r = await d.runMonth({ io: a.io, env: 'test', dryRun: false });
  assert.deepEqual(a.written.inserted, []);
  assert.ok(r.notes.some(n => /cap reached/.test(n)));
  // Resume after a crash between insert and completion: same op_id goes through insertIgnore (unique index + ignore-duplicates).
  const started = { months: { '2026-11': { status: 'started', startedAt: new Date(NOW - 7 * 3600e3).toISOString() } } };
  const b = fakeIO({ sidecar: threeUncovered, clusters: aiCluster, claude, driftRuns: started });
  const r2 = await d.runMonth({ io: b.io, env: 'test', dryRun: false });
  assert.equal(r2.eligibility.reason, 'retry-abandoned');
  assert.equal(b.written.inserted[0].op_id, 'test:2026-11:add:x');
});

test('runMonth: fading needs 10 reviewed exposures with no saves and no matching manual adds; expiry of 60-day pending rows', async () => {
  const shownPmids = Array.from({ length: 12 }, (_, i) => String(700 + i));
  const digest = shownPmids.map(p => ({ paper_id: `pmid_${p}`, pmid: p, doi: null, batch: '2026-07-05', added_date: '2026-07-05T09:00:00Z', sonnet_relevance: 5.5 }));
  const wearTerm = topics.loadCanonical(GOLDEN_TOPICS).topics.find(t => t.id === 'wearable-activity').searches[0].term;
  const es = async (term, pmids) => term === wearTerm ? pmids.filter(p => shownPmids.includes(p)) : [];
  const old = { id: 'old', kind: 'add', status: 'pending', created_at: '2026-08-01T00:00:00Z', trigger_pmids: [], draft: { searches: [] } };
  const a = fakeIO({ sidecar: {}, digest, dismissed: [{ batch: '2026-07-05' }], esearch: es, rows: [old] });
  const r = await d.runMonth({ io: a.io, env: 'test', dryRun: false });
  const wear = r.fading.find(f => f.topic === 'wearable-activity');
  assert.equal(wear.exposures, 12);
  assert.equal(wear.fade, true);
  assert.equal(a.written.inserted.length, 1);
  assert.equal(a.written.inserted[0].op_id, 'test:2026-11:fade:wearable-activity');
  assert.equal(a.written.inserted[0].topic_id, 'wearable-activity');
  assert.deepEqual(a.written.expired, ['old']);
  assert.ok(r.fading.find(f => f.topic === 'physical-function').reason.includes('no searches'));
  assert.ok(r.fading.find(f => f.topic === 'muscle-power').reason.includes('window'), 'a topic added 2026-10-29 has a short window');
  // A 120-day-old manual add matching the topic prevents the fade.
  const manual = { '650': { pmid: '650', doi: null, file: 'm.md', added: isoDaysAgo(120), via: 'manual', basis: 'intake' } };
  const es2 = async (term, pmids) => term === wearTerm ? pmids.filter(p => shownPmids.includes(p) || p === '650') : [];
  const b = fakeIO({ sidecar: manual, digest, dismissed: [{ batch: '2026-07-05' }], esearch: es2 });
  const r2 = await d.runMonth({ io: b.io, env: 'test', dryRun: false });
  assert.match(r2.fading.find(f => f.topic === 'wearable-activity').reason, /manual add/);
  assert.deepEqual(b.written.inserted, []);
  // Saved paper among the exposures -> keep; not-dismissed batches do not count as reviewed.
  const c = fakeIO({ sidecar: {}, digest, dismissed: [{ batch: '2026-07-05' }], esearch: es, saved: [{ paper_id: '700', pmid: '700' }] });
  const r3 = await d.runMonth({ io: c.io, env: 'test', dryRun: false });
  assert.match(r3.fading.find(f => f.topic === 'wearable-activity').reason, /saved/);
  const e = fakeIO({ sidecar: {}, digest, dismissed: [], esearch: es });
  const r4 = await d.runMonth({ io: e.io, env: 'test', dryRun: false });
  assert.match(r4.fading.find(f => f.topic === 'wearable-activity').reason, /0 reviewed exposures/);
});

function isoDaysAgo(n) { const x = new Date(NOW); x.setDate(x.getDate() - n); return x.toISOString().slice(0, 10); }

test('formatReport renders a full report', async () => {
  const { io } = fakeIO({ sidecar: threeUncovered, clusters: aiCluster });
  const r = await d.runMonth({ io, env: 'test', dryRun: true, noLlm: true });
  const text = d.formatReport(r);
  assert.match(text, /DRY RUN/);
  assert.match(text, /cluster "Balance Training and Falls": 101, 102, 103/);
  assert.match(text, /would draft and check/);
  assert.match(text, /None: nothing to ask this month/);
});
