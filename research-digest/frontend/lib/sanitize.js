// lib/sanitize.js — strict allowlist HTML sanitizer for full_text_summary.
//
// full_text_summary HTML (written by a full-text summary step, if you run one) uses
// a fixed set of tags: <h4>, <p>, <ul>, <li>, with inner text escaped at
// generation. This module provides a defense-in-depth layer
// at render time: any tag NOT in the allowlist is stripped, and any tag IN
// the allowlist has all attributes removed. So even if the pipeline ever
// emits unsanitized content, the library page cannot execute injected JS.
//
// UMD wrapper: works as a CommonJS module (for node:test) and as a browser
// global (for library.js via <script src="/lib/sanitize.js">).

(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.sanitize = factory();
  }
}(typeof self !== 'undefined' ? self : this, function () {
  const ALLOWED = new Set(['h4', 'p', 'ul', 'li']);
  // One token per match: a comment, a complete tag, or a lone '<'.
  // Every '<' in the input hits one of these alternatives, so the output
  // can only contain '<' as part of an allowed tag emitted below. That
  // rules out reassembly (`<<img>img …>`) and unfinished tags
  // (`<img onerror=… ` completed by the surrounding markup) alike.
  const TOKEN_RE = /<!--[\s\S]*?-->|<\/?([a-zA-Z][a-zA-Z0-9]*)\b[^>]*>|</g;

  function sanitize(html) {
    if (typeof html !== 'string') return '';
    return html.replace(TOKEN_RE, function (match, tag) {
      if (match === '<') return '&lt;';
      if (match.charAt(1) === '!') return '';
      const t = tag.toLowerCase();
      if (!ALLOWED.has(t)) return '';
      return (match.charAt(1) === '/' ? '</' : '<') + t + '>';
    });
  }

  return sanitize;
}));
