// Tests for retry-queue.js: the durability contract for unscored candidates.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');

const rq = require('./retry-queue');

function tmpQueuePath() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rq-'));
  return path.join(dir, 'retry-queue.json');
}

test('load returns an empty queue when the file does not exist', () => {
  const q = rq.load(tmpQueuePath());
  assert.deepEqual(q.papers, {});
  assert.deepEqual(q.grants, {});
});

test('load throws on a corrupt file instead of treating it as empty', () => {
  const p = tmpQueuePath();
  fs.writeFileSync(p, '{not json');
  assert.throws(() => rq.load(p), /corrupt/);
});

test('save is atomic: no temp file remains and the content round-trips', () => {
  const p = tmpQueuePath();
  const q = rq.emptyQueue();
  rq.upsertItems(q, 'papers', [{ id: 'a', title: 'A', batch: '2026-10-04' }]);
  rq.save(q, p);
  const leftovers = fs.readdirSync(path.dirname(p)).filter(f => f.startsWith('.retry-queue-'));
  assert.equal(leftovers.length, 0);
  const back = rq.load(p);
  assert.equal(back.papers.a.payload.title, 'A');
  assert.equal(back.papers.a.attempts, 0);
});

test('kinds are namespaced: a paper id and a grant id never collide', () => {
  const q = rq.emptyQueue();
  rq.upsertItems(q, 'papers', [{ id: 'X1' }]);
  rq.upsertItems(q, 'grants', [{ id: 'X1' }]);
  rq.removeItems(q, 'papers', ['X1']);
  assert.equal(Object.keys(q.papers).length, 0);
  assert.equal(Object.keys(q.grants).length, 1);
});

test('upsert preserves attempt history; recordAttempt parks after MAX_ATTEMPTS', () => {
  const q = rq.emptyQueue();
  rq.upsertItems(q, 'papers', [{ id: 'p1' }]);
  for (let i = 0; i < rq.MAX_ATTEMPTS - 1; i++) rq.recordAttempt(q, 'papers', ['p1'], 'boom');
  assert.equal(q.papers.p1.attempts, rq.MAX_ATTEMPTS - 1);
  assert.equal(q.papers.p1.parked, false);
  // Re-discovery refreshes the payload but keeps the count.
  rq.upsertItems(q, 'papers', [{ id: 'p1', title: 'newer' }]);
  assert.equal(q.papers.p1.attempts, rq.MAX_ATTEMPTS - 1);
  assert.equal(q.papers.p1.payload.title, 'newer');
  rq.recordAttempt(q, 'papers', ['p1'], 'boom again');
  assert.equal(q.papers.p1.parked, true);
  assert.equal(rq.activeItems(q, 'papers').length, 0);
  assert.deepEqual(rq.counts(q, 'papers'), { total: 1, active: 0, parked: 1 });
  // Payload is retained for reporting.
  assert.equal(q.papers.p1.payload.title, 'newer');
  assert.match(q.papers.p1.lastError, /boom again/);
});

test('recordAttempt ignores ids that are not queued', () => {
  const q = rq.emptyQueue();
  rq.recordAttempt(q, 'papers', ['ghost'], 'x');
  assert.deepEqual(q.papers, {});
});

test('mergeRetries: new discoveries win, retries are re-stamped to the current batch', () => {
  const candidates = [{ id: 'a', batch: '2026-10-11', title: 'fresh A' }];
  const retries = [
    { id: 'a', batch: '2026-10-04', title: 'stale A' },
    { id: 'b', batch: '2026-10-04', title: 'B' },
    { id: 'c', batch: '2026-09-27', originalBatch: '2026-09-20', title: 'C' },
  ];
  const { merged, added } = rq.mergeRetries(candidates, retries, '2026-10-11');
  assert.equal(added, 2);
  assert.equal(merged.length, 3);
  assert.equal(merged[0].title, 'fresh A');
  const b = merged.find(m => m.id === 'b');
  assert.equal(b.batch, '2026-10-11');
  assert.equal(b.originalBatch, '2026-10-04');
  assert.equal(b.retried, true);
  const c = merged.find(m => m.id === 'c');
  assert.equal(c.originalBatch, '2026-09-20'); // first discovery is kept
});

test('withLock serializes writers and breaks a stale lock', () => {
  const p = tmpQueuePath();
  fs.mkdirSync(path.dirname(p), { recursive: true });
  const lock = `${p}.lock`;
  // Fresh lock held by "another run": refuse.
  fs.writeFileSync(lock, '12345');
  assert.throws(() => rq.withLock(() => 1, p), /held by another run/);
  // Stale lock: broken, work runs, lock released.
  const old = new Date(Date.now() - rq.LOCK_STALE_MS - 1000);
  fs.utimesSync(lock, old, old);
  assert.equal(rq.withLock(() => 42, p), 42);
  assert.equal(fs.existsSync(lock), false);
});

test('withLock releases after an async fn settles, and on synchronous throw', async () => {
  const p = tmpQueuePath();
  const lock = `${p}.lock`;
  let during = null;
  const v = await rq.withLock(async () => { during = fs.existsSync(lock); await new Promise(r => setTimeout(r, 5)); return 7; }, p);
  assert.equal(v, 7);
  assert.equal(during, true);
  assert.equal(fs.existsSync(lock), false);
  assert.throws(() => rq.withLock(() => { throw new Error('sync boom'); }, p), /sync boom/);
  assert.equal(fs.existsSync(lock), false);
});

test('unknown kind is rejected', () => {
  const q = rq.emptyQueue();
  assert.throws(() => rq.upsertItems(q, 'things', [{ id: 1 }]), /unknown kind/);
});
