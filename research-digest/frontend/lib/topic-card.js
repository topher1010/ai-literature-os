/* ── lib/topic-card.js — the interest-drift suggestion card (Living Interests Phase 4) ──
 *
 * Pure HTML builder for one topic_suggestions row, used by app.js on /digest
 * (admin only; the data comes from the admin-only /api/topic-suggestions).
 * Every string from the row (titles, reasons, search terms, prompt text,
 * labels) goes through the escaper passed in. No DOM access, so it is unit
 * tested under node (lib/topic-card.test.js). Plain script in the browser
 * (window.TopicCard) and a CommonJS module under node.
 */
(function (root, factory) {
  if (typeof module !== 'undefined' && module.exports) module.exports = factory();
  else root.TopicCard = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  function escapeDefault(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function num(v) {
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function paperList(papers, esc) {
    if (!papers || !papers.length) return '';
    return '<ul class="topic-card-papers">' + papers.map(function (p) {
      const pmid = esc(p.pmid || '');
      const title = esc(p.title || p.file || pmid);
      const link = /^\d+$/.test(String(p.pmid || '')) ? '<a href="https://pubmed.ncbi.nlm.nih.gov/' + pmid + '/" target="_blank" rel="noopener">' + title + '</a>' : title;
      return '<li>' + link + (pmid ? ' <span class="topic-card-pmid">PMID ' + pmid + '</span>' : '') + '</li>';
    }).join('') + '</ul>';
  }

  function sampleList(summary, esc) {
    if (!summary || !Array.isArray(summary.top) || !summary.top.length) return '';
    return '<ul class="topic-card-sample">' + summary.top.slice(0, 6).map(function (s) {
      return '<li><span class="topic-card-score">' + esc(num(s.relevance) === null ? '' : num(s.relevance).toFixed(1)) + '</span> ' + esc(s.title || s.pmid || '') + '</li>';
    }).join('') + '</ul>';
  }

  // Returns the HTML for one card. `row` is a /api/topic-suggestions row.
  function renderSuggestionCard(row, esc) {
    esc = esc || escapeDefault;
    const id = esc(row.id);
    const hash = esc(row.draft_hash || '');
    const draft = row.draft || {};
    const ev = row.evidence || {};
    const label = esc(draft.label || row.theme_key || row.topic_id || 'this topic');
    const papers = Array.isArray(ev.papers) ? ev.papers : (row.trigger_pmids || []).map(function (p) { return { pmid: p }; });
    const n = papers.length;
    let head, buttons;

    if (row.kind === 'fade') {
      const exposures = num(ev.exposures);
      const days = num(ev.window && ev.window.days);
      head = 'No saves on <strong>' + label + '</strong> across ' + esc(exposures === null ? 'the' : exposures) + ' reviewed papers' +
        (days === null ? '' : ' in ' + esc(Math.round(days / 30)) + ' months') + '. Move it to lower priority?';
      buttons = [['fade', 'Fade', 'primary'], ['keep', 'Keep', 'secondary'], ['never', 'Never ask', 'secondary']];
    } else {
      const weekly = num(ev.weeklyVolume);
      const sample = ev.sample && ev.sample.random && ev.sample.random.summary ? ev.sample.random.summary : (ev.sample && ev.sample.random) || null;
      const shown = sample && num(sample.atOrAbove45);
      const scored = sample && num(sample.scored);
      head = 'You’ve added <strong>' + esc(n) + '</strong> paper' + (n === 1 ? '' : 's') + ' on <strong>' + label + '</strong> that no search covers. Add a weekly search?' +
        (weekly === null ? '' : ' About ' + esc(Math.round(weekly)) + ' papers a week') +
        (shown === null || scored === null ? (weekly === null ? '' : '.') : '; in a sample of ' + esc(scored) + ', ' + esc(shown) + ' would have shown at 4.5 or above.');
      buttons = [['add', 'Add', 'primary'], ['not-now', 'Not now', 'secondary'], ['never', 'Never', 'secondary']];
    }

    const searches = (draft.searches || []).map(function (s) {
      return '<div class="topic-card-search"><span class="topic-card-search-label">' + esc(s.label) + '</span> <code>' + esc(s.term) + '</code></div>';
    }).join('');
    const details =
      '<details class="topic-card-details"><summary>Details</summary>' +
      (n ? '<h4>' + (row.kind === 'fade' ? 'Reviewed papers (sample)' : 'Papers that triggered this') + '</h4>' + paperList(papers, esc) : '') +
      (draft.promptLine ? '<h4>Prompt line</h4><p class="topic-card-prompt">' + esc(draft.promptLine) + '</p>' : '') +
      (searches ? '<h4>Search' + ((draft.searches || []).length === 1 ? '' : 'es') + '</h4>' + searches : '') +
      (row.kind !== 'fade' && ev.sample && ev.sample.random ? '<h4>Top sample scores</h4>' + sampleList(ev.sample.random.summary || ev.sample.random, esc) : '') +
      (row.kind !== 'fade' && ev.sample && ev.sample.anchors && (ev.sample.anchors.summary || ev.sample.anchors).top ? '<h4>Your papers under the draft prompt</h4>' + sampleList(ev.sample.anchors.summary || ev.sample.anchors, esc) : '') +
      '</details>';

    const btns = buttons.map(function (b) {
      return '<button type="button" class="bar-btn ' + b[2] + ' topic-card-btn" data-action="' + b[0] + '">' + b[1] + '</button>';
    }).join('');

    return '<div class="topic-card" data-id="' + id + '" data-hash="' + hash + '" data-kind="' + esc(row.kind) + '">' +
      '<p class="topic-card-head">' + head + '</p>' +
      details +
      '<div class="topic-card-actions">' + btns + '<span class="topic-card-status" aria-live="polite"></span></div>' +
      '</div>';
  }

  // Text shown in place of the buttons after a decision.
  function decisionText(action, kind) {
    switch (action) {
      case 'add': return 'Accepted. The new search and prompt line go live with the next Sunday run.';
      case 'fade': return 'Accepted. The topic moves to lower priority with the next Sunday run.';
      case 'not-now': return 'Snoozed for 90 days.';
      case 'keep': return 'Kept for 180 days.';
      case 'never': return kind === 'fade' ? 'Never asked again for this topic.' : 'Never asked again for this theme.';
      default: return 'Recorded.';
    }
  }

  return { renderSuggestionCard: renderSuggestionCard, decisionText: decisionText, escape: escapeDefault };
});
