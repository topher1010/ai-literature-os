// api/_lib/test-helpers.js — route-test scaffolding. Not deployed (see
// .vercelignore). Stubs Node's https.request so routes run against a scripted
// PostgREST, and fakes the Vercel req/res objects.

'use strict';

const https = require('https');
const { EventEmitter } = require('events');
const { makeToken } = require('./auth');

process.env.SUPABASE_URL = 'https://stub.supabase.co';
process.env.SUPABASE_SERVICE_KEY = 'service-key';
process.env.DIGEST_ADMIN_PASSWORD = 'test-password';

function pathMatches(matcher, path) {
  return matcher instanceof RegExp ? matcher.test(path) : path.startsWith(matcher);
}

// Scripted responses keyed by (method, path prefix | RegExp), consumed in
// order. An unscripted call rejects with an error so a test cannot pass by
// accident. Restores https.request in t.after().
function stubSupabase(t) {
  const calls = [];
  const scripts = [];
  const orig = https.request;

  https.request = (opts, cb) => {
    const req = new EventEmitter();
    let written = '';
    req.write = (chunk) => {
      written += chunk;
    };
    req.end = () => {
      const call = {
        method: opts.method,
        path: opts.path,
        headers: opts.headers,
        body: written ? JSON.parse(written) : null,
      };
      calls.push(call);
      const script = scripts.find(
        (s) => s.method === opts.method && pathMatches(s.path, opts.path) && s.responses.length > 0
      );
      if (!script) {
        setImmediate(() => req.emit('error', new Error(`unscripted ${opts.method} ${opts.path}`)));
        return;
      }
      const r = script.responses.shift();
      const res = new EventEmitter();
      res.statusCode = r.status;
      setImmediate(() => {
        cb(res);
        const body = typeof r.body === 'string' ? r.body : JSON.stringify(r.body === undefined ? '' : r.body);
        if (body) res.emit('data', body);
        res.emit('end');
      });
    };
    return req;
  };
  t.after(() => {
    https.request = orig;
  });

  return {
    calls,
    on(method, path, ...responses) {
      scripts.push({ method, path, responses });
      return this;
    },
    sent(method, path) {
      return calls.filter((c) => c.method === method && pathMatches(path, c.path));
    },
  };
}

function fakeReq({ method = 'POST', body, admin = true, cookie } = {}) {
  const headers = {};
  if (cookie !== undefined) headers.cookie = cookie;
  else if (admin) headers.cookie = `digest-auth=${makeToken(process.env.DIGEST_ADMIN_PASSWORD)}`;
  return { method, headers, body };
}

function fakeRes() {
  const res = { statusCode: 200, headers: {}, body: undefined };
  res.status = (code) => {
    res.statusCode = code;
    return res;
  };
  res.json = (b) => {
    res.body = b;
    return res;
  };
  res.setHeader = (k, v) => {
    res.headers[String(k).toLowerCase()] = v;
    return res;
  };
  res.end = (b) => {
    if (b !== undefined) res.body = b;
    return res;
  };
  return res;
}

module.exports = { stubSupabase, fakeReq, fakeRes };
