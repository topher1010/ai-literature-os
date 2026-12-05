/**
 * text-utils.js — small pure helpers shared by the poll scripts.
 *
 * decodeEntities: PubMed efetch XML carries numeric character references
 * (`Salm&#xf3;n`) and named entities (`&amp;`). The site escapes everything it
 * renders, so undecoded entities display literally. Decode once at ingest
 * (added 2026-10-13).
 */

'use strict';

const NAMED = {
  amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ',
  ndash: '–', mdash: '—', hellip: '…',
  lsquo: '‘', rsquo: '’', ldquo: '“', rdquo: '”',
  deg: '°', micro: 'µ', plusmn: '±', times: '×',
  alpha: 'α', beta: 'β', gamma: 'γ', delta: 'δ',
};

function decodeEntities(input) {
  if (input === null || input === undefined) return input;
  const s = String(input);
  if (s.indexOf('&') === -1) return s;
  // Two passes handle double-encoded text such as `&amp;#xf3;`.
  let out = s;
  for (let pass = 0; pass < 2; pass++) {
    const next = out.replace(/&(#x[0-9a-f]{1,6}|#[0-9]{1,7}|[a-z][a-z0-9]{1,15});/gi, (m, ent) => {
      if (ent[0] === '#') {
        const hex = ent[1] === 'x' || ent[1] === 'X';
        const code = hex ? parseInt(ent.slice(2), 16) : parseInt(ent.slice(1), 10);
        if (!Number.isFinite(code) || code <= 0 || code > 0x10ffff) return m;
        try { return String.fromCodePoint(code); } catch { return m; }
      }
      const key = ent.toLowerCase();
      return Object.prototype.hasOwnProperty.call(NAMED, key) ? NAMED[key] : m;
    });
    if (next === out) break;
    out = next;
  }
  return out;
}

function decodeDeep(value) {
  if (typeof value === 'string') return decodeEntities(value);
  if (Array.isArray(value)) return value.map(decodeDeep);
  return value;
}

module.exports = { decodeEntities, decodeDeep, NAMED };
