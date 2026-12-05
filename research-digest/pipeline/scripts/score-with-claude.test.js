// Tests for score-with-claude.js — the pure decideAbort() threshold helper,
// validateScores(), the scoreAll() loop against a stub scorer, and one
// end-to-end subprocess run with a stub `claude` binary and no Supabase.
//
// Nothing here touches the network, the Claude CLI, or the real retry queue.

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');

const { decideAbort, validateScores, scoreAll } = require('./score-with-claude');
const rq = require('./retry-queue');
const { EMPTY_MCP_CONFIG } = require('./claude-p-args');

// ── decideAbort ──────────────────────────────────────────────────────────────

test('returns false when no batches ran (zero-batch run is not a failure)', () => {
  assert.equal(decideAbort(0, 0, 50), false);
});

test('returns false when no batches failed', () => {
  assert.equal(decideAbort(0, 10, 50), false);
});

test('returns false when failure rate equals the threshold (strict greater-than)', () => {
  assert.equal(decideAbort(5, 10, 50), false);
});

test('returns true when failure rate exceeds the threshold', () => {
  assert.equal(decideAbort(6, 10, 50), true);
  assert.equal(decideAbort(10, 10, 50), true);
});

test('respects custom thresholds', () => {
  assert.equal(decideAbort(1, 10, 10), false);
  assert.equal(decideAbort(2, 10, 10), true);
  assert.equal(decideAbort(8, 10, 90), false);
  assert.equal(decideAbort(10, 10, 90), true);
});

test('handles single-batch runs', () => {
  assert.equal(decideAbort(0, 1, 50), false);
  assert.equal(decideAbort(1, 1, 50), true);
  assert.equal(decideAbort(1, 1, 99), true);
  assert.equal(decideAbort(1, 1, 100), false);
});

test('treats NaN threshold as misconfigured = open (don\'t abort)', () => {
  assert.equal(decideAbort(10, 10, NaN), false);
  assert.equal(decideAbort(0, 0, NaN), false);
});

test('treats negative or undefined inputs defensively', () => {
  assert.equal(decideAbort(-1, 10, 50), false);
  assert.equal(decideAbort(5, -1, 50), false);
  assert.equal(decideAbort(0, 0, 50), false);
});

// ── validateScores ───────────────────────────────────────────────────────────

const batch = [{ id: 'a' }, { id: 'b' }, { id: 'c' }];

test('accepts exactly the expected ids with finite in-range scores', () => {
  const r = validateScores(batch, [
    { id: 'a', relevance: 7.5, surprise: 3, reason: 'ok' },
    { id: 'b', relevance: '4.0', surprise: 10 },   // numeric strings are coerced
    { id: 'c', relevance: 1, surprise: 1 },
  ]);
  assert.deepEqual(Object.keys(r.valid).sort(), ['a', 'b', 'c']);
  assert.equal(r.valid.b.relevance, 4);
  assert.deepEqual(r.missing, []);
  assert.deepEqual(r.invalid, []);
});

test('an incomplete array leaves the omitted ids as missing', () => {
  const r = validateScores(batch, [{ id: 'a', relevance: 5, surprise: 5 }]);
  assert.deepEqual(r.missing, ['b', 'c']);
});

test('out-of-range, NaN, and absent scores are invalid, not silently accepted', () => {
  const r = validateScores(batch, [
    { id: 'a', relevance: 11, surprise: 5 },
    { id: 'b', relevance: 'high', surprise: 5 },
    { id: 'c', surprise: 5 },
  ]);
  assert.deepEqual(r.invalid.sort(), ['a', 'b', 'c']);
  assert.deepEqual(Object.keys(r.valid), []);
});

test('unexpected ids are reported and ignored; duplicates keep the first', () => {
  const r = validateScores(batch, [
    { id: 'zzz', relevance: 9, surprise: 9 },
    { id: 'a', relevance: 2, surprise: 2 },
    { id: 'a', relevance: 9, surprise: 9 },
    { id: 'b', relevance: 5, surprise: 5 },
    { id: 'c', relevance: 5, surprise: 5 },
  ]);
  assert.deepEqual(r.unexpected, ['zzz']);
  assert.equal(r.valid.a.relevance, 2);
});

test('a non-array response counts every id as missing', () => {
  const r = validateScores(batch, { id: 'a' });
  assert.deepEqual(r.missing, ['a', 'b', 'c']);
});

// ── scoreAll with a stub scorer ──────────────────────────────────────────────

function tmpQueue() {
  const p = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'swc-')), 'retry-queue.json');
  return p;
}

test('scoreAll records missing items and failed batches against the queue and saves after each batch', () => {
  const items = Array.from({ length: 20 }, (_, i) => ({ id: `p${i}` })); // 2 batches of 15 + 5
  const queue = rq.emptyQueue();
  rq.upsertItems(queue, 'papers', items);
  const qp = tmpQueue();
  const origSave = rq.save;
  let saves = 0;
  rq.save = (q) => { saves += 1; origSave(q, qp); };
  const origLog = console.log; const origErr = console.error;
  console.log = () => {}; console.error = () => {};
  try {
    const scorer = (b) => {
      if (b[0].id === 'p15') throw new Error('timeout');
      // omit the last item of the first batch
      return b.slice(0, -1).map(p => ({ id: p.id, relevance: 6, surprise: 4 }));
    };
    const r = scoreAll('papers', items, scorer, queue, 'papers');
    assert.equal(r.totalBatches, 2);
    assert.equal(r.scoringFailed, 1);
    assert.equal(r.missingTotal, 1);
    assert.equal(Object.keys(r.allScores).length, 14);
    assert.equal(queue.papers.p14.attempts, 1);
    assert.match(queue.papers.p14.lastError, /missing/);
    assert.equal(queue.papers.p15.attempts, 1);
    assert.match(queue.papers.p15.lastError, /timeout/);
    assert.equal(queue.papers.p0.attempts, 0);
    assert.equal(saves, 2);
    assert.equal(fs.existsSync(qp), true);
  } finally {
    rq.save = origSave; console.log = origLog; console.error = origErr;
  }
});

// ── End-to-end subprocess: stub claude, no Supabase ─────────────────────────

test('subprocess run persists the working set, settles below-threshold items, retains selected ones when Supabase is unconfigured', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'swc-e2e-'));
  const runDir = path.join(dir, 'run');
  fs.mkdirSync(runDir);
  const queuePath = path.join(dir, 'retry-queue.json');

  // Stub claude: reads the prompt, returns a JSON envelope. Scores every id in
  // the prompt except the one whose id contains "omit"; relevance from the title.
  const stub = path.join(dir, 'claude');
  const argvLog = path.join(dir, 'argv.jsonl');
  fs.writeFileSync(stub, `#!/usr/bin/env node
require('fs').appendFileSync(process.env.STUB_ARGV_LOG, JSON.stringify(process.argv.slice(2)) + '\\n');
let input='';process.stdin.on('data',d=>input+=d).on('end',()=>{
  const ids=[...input.matchAll(/ID: (\\S+)\\nTitle: (\\S+)/g)];
  const scores=ids.filter(m=>!m[1].includes('omit')).map(m=>({id:m[1],relevance:Number(m[2]),surprise:5,reason:'r'}));
  if (/Summarize these \\d+ papers/.test(input)) {
    const s=ids.map(m=>({id:m[1],summary:'s',whyItMatters:'w'}));
    process.stdout.write(JSON.stringify({type:'result',is_error:false,result:JSON.stringify(s),modelUsage:{'claude-stub-1':{}},total_cost_usd:0.01}));
  } else {
    process.stdout.write(JSON.stringify({type:'result',is_error:false,result:JSON.stringify(scores),modelUsage:{'claude-stub-1':{}},total_cost_usd:0.02}));
  }
});`);
  fs.chmodSync(stub, 0o755);

  // Titles double as the relevance the stub returns.
  const papers = [
    { id: 'keep1', title: '8.0', abstract: 'x', batch: '2026-10-11' },
    { id: 'drop1', title: '2.0', abstract: 'x', batch: '2026-10-11' },
    { id: 'omit1', title: '7.0', abstract: 'x', batch: '2026-10-11' },
  ];
  fs.writeFileSync(path.join(runDir, 'embedded-papers.json'), JSON.stringify(papers));

  // The run uses the frozen test topics, so a user's own config cannot change it.
  const env = { ...process.env, DIGEST_RUN_DIR: runDir, DIGEST_RETRY_QUEUE: queuePath, CLAUDE_BIN: stub, STUB_ARGV_LOG: argvLog,
    DIGEST_TOPICS_FILE: path.join(__dirname, '..', 'tests', 'fixtures', 'topics-golden.json') };
  delete env.SUPABASE_URL; delete env.SUPABASE_SERVICE_KEY;
  const res = spawnSync(process.execPath, [path.join(__dirname, 'score-with-claude.js'), 'papers'], { env, encoding: 'utf8' });

  assert.equal(res.status, 1, res.stdout + res.stderr); // supabase-unconfigured exits 1
  // Zero tools: every call carries the four zero-tool flags with their exact values.
  const argvs = fs.readFileSync(argvLog, 'utf8').trim().split('\n').map(JSON.parse);
  assert.ok(argvs.length > 0);
  for (const argv of argvs) {
    assert.equal(argv[argv.indexOf('--tools') + 1], '');
    assert.equal(argv[argv.indexOf('--mcp-config') + 1], EMPTY_MCP_CONFIG);
    assert.ok(argv.includes('--strict-mcp-config'));
    assert.equal(argv[argv.indexOf('--permission-prompts') + 1], 'none');
    assert.ok(!argv.includes('--allowedTools'));
  }
  const q = rq.load(queuePath);
  assert.equal(q.papers.drop1, undefined, 'below-threshold decision settles the item');
  assert.ok(q.papers.keep1, 'selected but unwritten item is retained');
  assert.equal(q.papers.keep1.attempts, 0);
  assert.ok(q.papers.omit1, 'omitted item is retained');
  assert.equal(q.papers.omit1.attempts, 1);
  assert.match(q.papers.omit1.lastError, /missing/);
  const report = JSON.parse(fs.readFileSync(path.join(runDir, 'run-report.json'), 'utf8'));
  assert.equal(report.events.at(-1).result, 'supabase-unconfigured');
  assert.equal(fs.existsSync(`${queuePath}.lock`), false, 'lock released');
});
