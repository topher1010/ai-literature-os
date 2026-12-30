'use strict';
// Every object in schema.sql has explicit permissions, and they are the
// intended ones. No database: the file's CREATE, GRANT and REVOKE statements
// are replayed on a small model, once with Supabase's older defaults (every new
// object open to all three roles) and once with the newer ones (closed).
// A statement the model does not understand fails the test.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const SCHEMA = fs.readFileSync(path.join(__dirname, '..', 'schema.sql'), 'utf8');
const FRONTEND = path.join(__dirname, '..', '..', 'frontend');

const READ = ['SELECT'];
const UPSERT = ['INSERT', 'SELECT', 'UPDATE'];
const WRITE = ['DELETE', ...UPSERT];
// name: [visitors (anon and authenticated), service_role]
const INTENDED = {
  digest_papers: [READ, UPSERT],
  digest_grants: [READ, UPSERT],
  public_papers: [READ, []],
  papers: [[], WRITE],
  dismissed_batches: [READ, UPSERT],
  flagged_grants: [READ, WRITE],
  save_events: [[], ['INSERT', 'SELECT']],
  topic_suggestions: [[], UPSERT],
  digest_papers_id_seq: [[], ['USAGE']],
  digest_grants_id_seq: [[], ['USAGE']],
  papers_id_seq: [[], ['USAGE']],
  save_events_id_seq: [[], ['USAGE']],
};

const ALL = {
  relation: ['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER', 'MAINTAIN'],
  sequence: ['SELECT', 'UPDATE', 'USAGE'],
  function: ['EXECUTE'],
};
const ROLES = ['public', 'anon', 'authenticated', 'service_role'];
const bare = (name) => name.trim().replace(/"/g, '').replace(/^public\./i, '').toLowerCase();

function statements(sql) {
  return sql.replace(/--.*$/gm, '').replace(/\$\$[\s\S]*?\$\$/g, "'body'")
    .split(';').map((s) => s.replace(/\s+/g, ' ').trim()).filter(Boolean);
}

function replay(sql, openByDefault) {
  const objects = new Map();   // name -> { kind, roles: Map(role -> Set of privileges) }
  const create = (name, kind) => {
    if (objects.has(name)) return;
    const open = (role) => (role === 'public' ? kind === 'function' : openByDefault);
    objects.set(name, { kind, roles: new Map(ROLES.map((r) => [r, new Set(open(r) ? ALL[kind] : [])])) });
  };
  for (const s of statements(sql)) {
    let m = s.match(/^CREATE (?:OR REPLACE )?(?:TEMP\w* |UNLOGGED |MATERIALIZED |RECURSIVE )*(TABLE|VIEW|SEQUENCE|FUNCTION|PROCEDURE) (?:IF NOT EXISTS )?([\w."]+)/i);
    if (m) {
      const kind = { SEQUENCE: 'sequence', FUNCTION: 'function', PROCEDURE: 'function' }[m[1].toUpperCase()] || 'relation';
      create(bare(m[2]), kind);
      if (m[1].toUpperCase() === 'TABLE') {
        const serial = /[(,] ?"?(\w+)"? (?:(?:BIG|SMALL)?SERIAL\d?\b|\w+ GENERATED [\w ]*AS IDENTITY)/gi;
        for (const c of s.matchAll(serial)) create(`${bare(m[2])}_${c[1].toLowerCase()}_seq`, 'sequence');
      }
      continue;
    }
    if (!/^(GRANT|REVOKE|ALTER DEFAULT PRIVILEGES)\b/i.test(s)) continue;
    if (/ ON SCHEMA /i.test(s)) continue;
    m = s.match(/^(GRANT|REVOKE) ([\w, ]+?) ON (?:(TABLE|SEQUENCE|FUNCTION|PROCEDURE) )?((?!ALL )[\w.", ()]+?) (?:TO|FROM) ([\w", ]+)$/i);
    assert.ok(m, `not understood, write it more simply: ${s}`);
    const grant = m[1].toUpperCase() === 'GRANT';
    for (const name of m[4].replace(/\([^)]*\)/g, '').split(',').map(bare)) {
      const object = objects.get(name);
      assert.ok(object, `${name} is not created before: ${s}`);
      const privileges = /^ALL( PRIVILEGES)?$/i.test(m[2]) ? ALL[object.kind] : m[2].toUpperCase().split(',').map((p) => p.trim());
      for (const role of m[5].split(',').map(bare)) {
        assert.ok(object.roles.has(role), `unknown role ${role} in: ${s}`);
        for (const p of privileges) object.roles.get(role)[grant ? 'add' : 'delete'](p);
      }
    }
  }
  return objects;
}

for (const [defaults, open] of [['older Supabase defaults (open)', true], ['newer Supabase defaults (closed)', false]]) {
  test(`every object has exactly the intended permissions: ${defaults}`, () => {
    const objects = replay(SCHEMA, open);
    assert.deepEqual([...objects.keys()].sort(), Object.keys(INTENDED).sort(),
      'schema.sql and INTENDED list different objects: decide who may use a new one');
    for (const [name, { roles }] of objects) {
      const [visitors, service] = INTENDED[name];
      const wanted = { public: [], anon: visitors, authenticated: visitors, service_role: service };
      for (const role of ROLES) assert.deepEqual([...roles.get(role)].sort(), wanted[role], `${role} on ${name}`);
    }
  });
}

test('row level security is on for every table', () => {
  const tables = [...SCHEMA.matchAll(/^CREATE TABLE IF NOT EXISTS public\.(\w+)/gm)].map((m) => m[1]);
  assert.equal(tables.length, 7);
  for (const t of tables) assert.match(SCHEMA, new RegExp(`^ALTER TABLE public\\.${t}\\s+ENABLE ROW LEVEL SECURITY;`, 'm'));
});

test('visitors can read what the pages request, and nothing else', () => {
  const requested = new Set();
  for (const page of ['app.js', 'library.js', 'grants.js']) {
    for (const m of fs.readFileSync(path.join(FRONTEND, page), 'utf8').matchAll(/\/rest\/v1\/(\w+)/g)) requested.add(m[1]);
  }
  const readable = Object.keys(INTENDED).filter((name) => INTENDED[name][0].length);
  assert.deepEqual([...requested].sort(), readable.sort());
});

test('the model notices a table, view, sequence or function without its own lines', () => {
  const roles = (sql, name, open) => Object.fromEntries([...replay(sql, open).get(name).roles].map(([r, p]) => [r, p.size]));
  assert.equal(roles('CREATE VIEW public.v AS SELECT 1;', 'v', true).anon, ALL.relation.length);
  assert.equal(roles('CREATE TABLE t (id BIGSERIAL PRIMARY KEY);', 't_id_seq', true).anon, ALL.sequence.length);
  assert.equal(roles('CREATE FUNCTION f() RETURNS int AS $$ x $$;', 'f', false).public, 1);
  assert.throws(() => replay('CREATE TABLE t (a int); GRANT ALL ON ALL TABLES IN SCHEMA public TO anon;', false), /not understood/);
});
