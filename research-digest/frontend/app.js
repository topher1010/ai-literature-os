/* ── Research Digest — app.js (weekly digest page, /digest) ──
 *
 * Reads digest_papers + dismissed_batches with the anon key. Admin state
 * (which papers are already in the saved library / vault) comes from the
 * admin-only /api/library-state snapshot via lib/admin.js; anonymous
 * visitors see no save state at all — the curated picks live at `/`.
 */

const SUPABASE_URL = 'YOUR_SUPABASE_URL';
const SUPABASE_ANON_KEY = 'YOUR_SUPABASE_ANON_KEY';

// Display cutoff on Sonnet relevance. Rows at or above are expanded; the
// rest sit behind a per-batch "Show N more" expander. Chosen 2026-10-12 from
// six months of saves (keeps 93% of historical saves at ~22 rows/week).
const DISPLAY_CUTOFF = 4.5;

let allPapers = [];
let isAdmin = false;
let dismissedBatches = new Set(); // batch keys with a server-side "Done reviewing"
let libraryState = null;          // { rows, map, pendingCount } from /api/library-state, or null
let libraryStateFailed = false;   // admin request failed → render "state unavailable"
const openExpanders = new Set();  // batch keys whose lower-score expander is open

// Stable identifier for a paper. Prefer the canonical paper_id from digest_papers;
// fall back to PMID or DOI for legacy rows that predate paper_id.
function paperId(p) {
  return p.paper_id || p.pmid || p.doi || '';
}

async function loadDismissedBatches() {
  // Source of truth for "Done reviewing" — replaces the old per-browser
  // localStorage['reviewedBatches']. Anon can SELECT this table; only the
  // admin-only /api/dismiss-batch route writes to it.
  try {
    const res = await fetch(
      SUPABASE_URL + '/rest/v1/dismissed_batches?select=batch',
      {
        headers: {
          'apikey': SUPABASE_ANON_KEY,
          'Authorization': 'Bearer ' + SUPABASE_ANON_KEY
        }
      }
    );
    if (!res.ok) return new Set();
    const rows = await res.json();
    return new Set(rows.map(r => r.batch));
  } catch (e) {
    return new Set();
  }
}

// PostgREST caps any single response at 1000 rows. digest_papers passed that
// mark in 2026, so a plain `select=*` silently truncated the feed — and because
// the sort is by combined score, the rows that vanished were the low-scoring
// tail of every week. Two defenses below: exclude dismissed batches in the query
// itself (so they don't eat into the cap), and page with Range headers.
const PAGE_SIZE = 1000;

async function loadPapers(dismissed) {
  let query = SUPABASE_URL +
    '/rest/v1/digest_papers?select=*' +
    // paper_id breaks score/date ties so page boundaries stay stable —
    // without it, tied rows can repeat or vanish across Range requests.
    '&order=sonnet_combined.desc.nullslast,added_date.desc,paper_id.asc';

  const keys = [...dismissed].filter(b => b && b !== 'legacy' && !/["\\]/.test(b));
  if (keys.length) {
    // `batch.not.in.(...)` on its own would also drop NULL-batch rows, since
    // NULL NOT IN (...) evaluates to NULL — hence the explicit is.null branch.
    const expr = '(batch.is.null,batch.not.in.(' +
      keys.map(k => '"' + k + '"').join(',') + '))';
    query += '&or=' + encodeURIComponent(expr);
  }

  const rows = [];
  for (let page = 0; page < 20; page++) {
    const from = rows.length;
    const res = await fetch(query, {
      headers: {
        'apikey': SUPABASE_ANON_KEY,
        'Authorization': 'Bearer ' + SUPABASE_ANON_KEY,
        'Range-Unit': 'items',
        'Range': from + '-' + (from + PAGE_SIZE - 1)
      }
    });
    if (!res.ok) throw new Error('digest_papers request failed: ' + res.status);
    const batchRows = await res.json();
    if (!batchRows.length) break;
    rows.push(...batchRows);
  }

  // Safety net: a dismissed 'legacy' (NULL batch) can't be expressed in the
  // query above, and old rows may predate server-side dismissals entirely.
  return rows.filter(p => !dismissed.has(p.batch || 'legacy'));
}

async function init() {
  isAdmin = DigestAdmin.isAdmin();
  DigestAdmin.applyAdminMode(isAdmin);

  // The dismissal list narrows the papers query server-side, so it has to be
  // in hand before that fetch. Library state (admin only) loads alongside.
  dismissedBatches = await loadDismissedBatches();

  const [papers, state] = await Promise.all([
    loadPapers(dismissedBatches),
    isAdmin ? DigestAdmin.loadLibraryState() : Promise.resolve(null)
  ]);
  allPapers = papers;
  libraryState = state;
  libraryStateFailed = isAdmin && !state;

  renderMeta();
  renderPapers(allPapers);
  if (isAdmin) loadTopicSuggestions();

  const container = document.getElementById('papers');

  // Delegated: per-card toggles (summary / why / abstract / full summary).
  container.addEventListener('click', e => {
    const btn = e.target.closest('[data-toggle]');
    if (!btn) return;
    const card = btn.closest('.paper-card');
    const target = card && card.querySelector('.' + btn.dataset.toggle + '-text');
    if (!target) return;
    const isHidden = target.classList.toggle('hidden');
    btn.setAttribute('aria-expanded', isHidden ? 'false' : 'true');
    btn.textContent = btn.dataset.label + (isHidden ? ' \u25BE' : ' \u25B4');
  });

  // Delegated: per-batch lower-score expander.
  container.addEventListener('click', e => {
    const btn = e.target.closest('.batch-expander');
    if (!btn) return;
    const key = btn.dataset.batch;
    const more = container.querySelector('.batch-more[data-batch="' + CSS.escape(key) + '"]');
    if (!more) return;
    const open = more.classList.toggle('hidden') === false;
    if (open) openExpanders.add(key); else openExpanders.delete(key);
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    btn.textContent = expanderLabel(Number(btn.dataset.count), open);
  });

  // Delegated: one-click "Save to vault" (admin only).
  container.addEventListener('click', e => {
    const btn = e.target.closest('.save-btn');
    if (!btn || !isAdmin) return;
    savePaper(btn);
  });

  // Batch dismiss (two-step confirmation)
  container.addEventListener('click', e => {
    const btn = e.target.closest('.batch-dismiss');
    if (!btn || !isAdmin) return;

    const batch = btn.dataset.batch;

    if (btn.dataset.confirming) {
      // Second click — do it
      dismissBatch(batch, btn);
    } else {
      // First click — ask for confirmation
      btn.dataset.confirming = 'true';
      btn.textContent = '';
      const span = document.createElement('span');
      span.style.color = 'var(--error)';
      span.textContent = 'Remove this batch? ';
      const strong = document.createElement('strong');
      strong.textContent = 'Confirm';
      const sep = document.createTextNode(' \u00B7 ');
      const em = document.createElement('em');
      em.textContent = 'Cancel';
      btn.append(span, strong, sep, em);

      // Cancel on click outside or explicit cancel
      const cancel = () => {
        delete btn.dataset.confirming;
        btn.textContent = 'Done reviewing';
      };

      btn.addEventListener('click', function handler(ev) {
        if (ev.target.tagName === 'EM') {
          ev.stopPropagation();
          cancel();
          btn.removeEventListener('click', handler);
        }
      });

      // Auto-cancel after 5 seconds
      setTimeout(() => {
        if (btn.dataset.confirming) cancel();
      }, 5000);
    }
  });

  DigestAdmin.setupLoginModal(isAdmin);
}

// ── Save to vault ──────────────────────────────────────────────────────────────

async function savePaper(btn) {
  const card = btn.closest('.paper-card');
  const pid = btn.dataset.paperId;
  const paper = allPapers.find(p => paperId(p) === pid);
  if (!paper || !card) return;

  // A retry after a failure carries the same op_id so the server collapses
  // the two attempts into one save_events row.
  const opId = btn.dataset.opId || crypto.randomUUID();
  btn.dataset.opId = opId;
  const originalLabel = btn.textContent;

  btn.disabled = true;
  btn.textContent = 'Saving\u2026';

  let res;
  try {
    res = await fetch('/api/save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        paper_id: pid,
        op_id: opId,
        ui: {
          cutoff: DISPLAY_CUTOFF,
          expander_open: openExpanders.has(paper.batch || 'legacy')
        }
      })
    });
  } catch (e) {
    console.error('Save failed:', e);
    btn.disabled = false;
    btn.textContent = 'Connection error \u2014 retry';
    return;
  }

  if (res.status === 401) {
    btn.textContent = 'Session expired \u2014 reload';
    setTimeout(() => location.reload(), 2000);
    return;
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    console.error('Save failed:', res.status, err);
    btn.disabled = false;
    btn.textContent = res.status === 409 ? 'Ambiguous match \u2014 see console' : 'Save failed \u2014 retry';
    if (res.status !== 409) setTimeout(() => { if (!btn.disabled) btn.textContent = originalLabel; }, 4000);
    return;
  }

  const data = await res.json();
  const row = {
    paper_id: data.library_id,
    pmid: paper.pmid || null,
    doi: paper.doi || null,
    digest_paper_id: pid,
    synced_to_vault: true,
    vault_imported: data.state === 'imported'
  };
  // Keep the in-memory snapshot current so a later re-render (e.g. after a
  // batch dismissal) still shows this card as queued.
  // If the initial snapshot failed, start one now so this result survives.
  if (!libraryState) libraryState = { rows: [], map: new Map(), pendingCount: 0 };
  for (const k of [row.paper_id, row.pmid, DigestAdmin.normalizeDoi(row.doi), pid, pid.toLowerCase()]) {
    if (k) libraryState.map.set(String(k), row);
  }
  // Update only this card's slot: no re-render, no scroll, expander untouched.
  const slot = card.querySelector('.save-slot');
  if (slot) slot.innerHTML = saveSlotHtml(paper, row);
}

// Markup for the admin save slot in a card's provenance row.
function saveSlotHtml(p, stateRow) {
  if (!isAdmin) return '';
  const id = esc(paperId(p));
  const row = stateRow !== undefined ? stateRow : DigestAdmin.lookupState(libraryState, p);
  const saveBtn = (label) =>
    '<button class="save-btn" data-paper-id="' + id + '" type="button">' + label + '</button>';

  if (row) {
    // Every library row is queued since the 2026-10-12 backfill; the
    // 'saved_unqueued' label remains only as a diagnostic.
    const v = DigestAdmin.vaultLabel(row);
    return '<span class="vault-badge ' + v.cls + '">' + v.label + '</span>';
  }
  if (libraryStateFailed) {
    return '<span class="vault-badge vault-unavailable" title="Could not load library state">State unavailable</span>' +
      saveBtn('Save to vault');
  }
  return saveBtn('Save to vault');
}

function renderMeta() {
  const el = document.getElementById('hero-stats');
  if (!el) return;
  const count = allPapers.length;
  const aboveCutoff = allPapers.filter(p => p.sonnet_relevance != null && p.sonnet_relevance >= DISPLAY_CUTOFF).length;
  // Derive "updated" from most recent added_date
  const dates = allPapers.map(p => p.added_date).filter(Boolean).sort();
  const latest = dates.length > 0 ? dates[dates.length - 1] : null;
  const updated = latest ? new Date(latest).toLocaleDateString('en-US', {
    year: 'numeric', month: 'long', day: 'numeric'
  }) : '';

  // Build stat chips via DOM
  el.textContent = '';
  const addChip = (text, cls) => {
    const span = document.createElement('span');
    span.className = 'stat-chip' + (cls ? ' ' + cls : '');
    span.textContent = text;
    el.appendChild(span);
  };
  addChip(count + ' papers');
  if (updated) addChip('Updated ' + updated);
  if (count > 0) addChip(aboveCutoff + ' at or above ' + DISPLAY_CUTOFF, 'ai-scored');

  // Week jump chips
  const weeksEl = document.getElementById('hero-weeks');
  if (weeksEl) {
    weeksEl.textContent = '';
    const batchSet = new Set(allPapers.map(p => p.batch || 'legacy'));
    const sortedBatches = [...batchSet].sort((a, b) => batchSortKey(b).localeCompare(batchSortKey(a)));
    if (sortedBatches.length > 1) {
      const label = document.createElement('span');
      label.className = 'hero-weeks-label';
      label.textContent = 'Jump to';
      weeksEl.appendChild(label);
      sortedBatches.forEach(key => {
        const a = document.createElement('a');
        a.className = 'week-chip';
        a.href = '#batch-' + key;
        a.textContent = batchChipLabel(key);
        weeksEl.appendChild(a);
      });
    }
  }
}

// ── Batch Dismiss ──────────────────────────────────────────────────────────────

async function dismissBatch(batch, btn) {
  // Persist server-side so dismissals apply across every browser/visitor.
  // Optimistically remove from UI; revert if the API call fails.
  const originalLabel = 'Done reviewing';
  btn.disabled = true;
  btn.textContent = 'Removing...';

  try {
    const res = await fetch('/api/dismiss-batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ batch })
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      console.error('Dismiss batch failed:', res.status, err);
      btn.disabled = false;
      btn.textContent = res.status === 401 ? 'Session expired — reload' : 'Error — try again';
      if (res.status === 401) setTimeout(() => location.reload(), 2000);
      else setTimeout(() => { btn.textContent = originalLabel; }, 3000);
      return;
    }
  } catch (e) {
    console.error('Dismiss batch failed:', e);
    btn.disabled = false;
    btn.textContent = 'Error — try again';
    setTimeout(() => { btn.textContent = originalLabel; }, 3000);
    return;
  }

  dismissedBatches.add(batch);

  // Remember which week comes next (older) so the viewport can follow it down
  // — dismissing from the footer button otherwise drops you somewhere random.
  const orderedBatches = [...new Set(allPapers.map(p => p.batch || 'legacy'))]
    .sort((a, b) => batchSortKey(b).localeCompare(batchSortKey(a)));
  const nextBatch = orderedBatches[orderedBatches.indexOf(batch) + 1];

  allPapers = allPapers.filter(p => (p.batch || 'legacy') !== batch);
  renderPapers(allPapers);
  renderMeta();

  // Jump to the next week's anchor, not its header: the header is sticky, so
  // once its real position is above the viewport it is pinned on screen and
  // scrollIntoView on it is a no-op. Instant, because the distance is a whole
  // week of cards.
  if (nextBatch) {
    const nextAnchor = document.getElementById('batch-' + nextBatch);
    if (nextAnchor) nextAnchor.scrollIntoView({ block: 'start', behavior: 'instant' });
  }
}

// ── Sorting & grouping ────────────────────────────────────────────────────────

const RELEVANCE_ORDER = { high: 0, medium: 1, low: 2 };
const KEYWORD_LEVELS = ['high', 'medium', 'low'];

// Scored rows: relevance desc, paper_id asc. Surprise stays in the data but
// is out of the ranking (decision 2026-10-12).
function sortScored(papers) {
  return [...papers].sort((a, b) =>
    (b.sonnet_relevance - a.sonnet_relevance) || String(a.paper_id).localeCompare(String(b.paper_id)));
}

function sortKeyword(papers) {
  return [...papers].sort((a, b) => {
    const ra = RELEVANCE_ORDER[a.relevance] ?? 2;
    const rb = RELEVANCE_ORDER[b.relevance] ?? 2;
    if (ra !== rb) return ra - rb;
    return (b.pub_date || '').localeCompare(a.pub_date || '');
  });
}

function expanderLabel(count, open) {
  return open
    ? 'Hide ' + count + ' lower-scoring \u25B4'
    : 'Show ' + count + ' more (relevance below ' + DISPLAY_CUTOFF + ') \u25BE';
}

function batchLabelFor(batchKey) {
  if (batchKey === 'legacy') return 'Earlier Papers';
  if (batchKey.includes('-W')) return 'Week ' + batchKey;
  const d = new Date(batchKey + 'T00:00:00');
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
}

function renderPapers(papers) {
  const container = document.getElementById('papers');
  const empty = document.getElementById('empty');

  if (!papers.length) {
    container.textContent = '';
    empty.classList.remove('hidden');
    return;
  }

  empty.classList.add('hidden');

  // Group by batch (newest first), fallback batch for legacy papers
  const batches = {};
  for (const p of papers) {
    const batch = p.batch || 'legacy';
    if (!batches[batch]) batches[batch] = [];
    batches[batch].push(p);
  }

  // Sort batch keys: newest first, legacy last
  const batchKeys = Object.keys(batches).sort((a, b) => {
    return batchSortKey(b).localeCompare(batchSortKey(a));
  });

  const fragment = document.createDocumentFragment();

  // Helper to append nodes from an HTML string
  const appendHtml = (parent, html) => {
    if (!html) return;
    const temp = document.createElement('div');
    temp.innerHTML = html; // eslint-disable-line -- all content goes through esc()
    while (temp.firstChild) parent.appendChild(temp.firstChild);
  };

  for (const batchKey of batchKeys) {
    const batchPapers = batches[batchKey];
    const scored = sortScored(batchPapers.filter(p => p.sonnet_relevance != null));
    const keywordOnly = batchPapers.filter(p => p.sonnet_relevance == null);
    const above = scored.filter(p => p.sonnet_relevance >= DISPLAY_CUTOFF);
    const below = scored.filter(p => p.sonnet_relevance < DISPLAY_CUTOFF);

    const batchLabel = batchLabelFor(batchKey);
    const batchCount = batchPapers.length;

    // Scroll target for this week (#batch-* chips and the post-dismiss jump).
    // Zero-height and not sticky, so it always reports the week's real position.
    const batchAnchor = document.createElement('div');
    batchAnchor.className = 'batch-anchor';
    batchAnchor.id = 'batch-' + batchKey;
    fragment.appendChild(batchAnchor);

    // Batch header
    const batchHeader = document.createElement('div');
    batchHeader.className = 'batch-header';
    batchHeader.dataset.batch = batchKey;

    const batchInfo = document.createElement('div');
    batchInfo.className = 'batch-info';

    const batchTitleEl = document.createElement('h2');
    batchTitleEl.className = 'batch-title';
    batchTitleEl.textContent = batchLabel;

    const batchCountEl = document.createElement('span');
    batchCountEl.className = 'batch-count';
    batchCountEl.textContent = scored.length
      ? above.length + ' of ' + batchCount + ' at or above ' + DISPLAY_CUTOFF
      : batchCount + (batchCount === 1 ? ' entry' : ' entries');

    batchInfo.append(batchTitleEl, batchCountEl);

    const dismissBtn = document.createElement('button');
    dismissBtn.className = 'batch-dismiss admin-only';
    dismissBtn.dataset.batch = batchKey;
    dismissBtn.title = 'Remove this batch from scout feed';
    dismissBtn.textContent = 'Done reviewing';

    batchHeader.append(batchInfo, dismissBtn);
    fragment.appendChild(batchHeader);

    // Expanded rows (at or above the cutoff)
    appendHtml(fragment, above.map(p => paperCard(p)).join(''));

    // Lower-scoring rows behind the expander. A batch with nothing above the
    // cutoff still shows its header and this control.
    if (below.length > 0) {
      const open = openExpanders.has(batchKey);
      const expander = document.createElement('button');
      expander.className = 'batch-expander';
      expander.type = 'button';
      expander.dataset.batch = batchKey;
      expander.dataset.count = String(below.length);
      expander.setAttribute('aria-expanded', open ? 'true' : 'false');
      expander.textContent = expanderLabel(below.length, open);
      fragment.appendChild(expander);

      const more = document.createElement('div');
      more.className = 'batch-more' + (open ? '' : ' hidden');
      more.dataset.batch = batchKey;
      appendHtml(more, below.map(p => paperCard(p)).join(''));
      fragment.appendChild(more);
    }

    if (keywordOnly.length > 0) {
      appendHtml(fragment, sectionHeader('Keyword-Matched', keywordOnly.length + ' additional papers \u2014 keyword scoring'));
      appendHtml(fragment, sortKeyword(keywordOnly).map(p => paperCard(p)).join(''));
    }

    // Footer twin of the batch header. Working through a week ends at the
    // bottom of it, so the "Done reviewing" action lives at both ends.
    const batchFooter = document.createElement('div');
    batchFooter.className = 'batch-footer admin-only';
    batchFooter.dataset.batch = batchKey;

    const footerLabel = document.createElement('span');
    footerLabel.className = 'batch-footer-label';
    footerLabel.textContent = 'End of ' + batchLabel;

    const footerDismiss = document.createElement('button');
    footerDismiss.className = 'batch-dismiss admin-only';
    footerDismiss.dataset.batch = batchKey;
    footerDismiss.title = 'Remove this batch from scout feed';
    footerDismiss.textContent = 'Done reviewing';

    batchFooter.append(footerLabel, footerDismiss);
    fragment.appendChild(batchFooter);
  }

  container.textContent = '';
  container.appendChild(fragment);
}

function sectionHeader(title, subtitle) {
  return '<div class="section-header">' +
    '<h3 class="section-title">' + title + '</h3>' +
    (subtitle ? '<span class="section-sub">' + subtitle + '</span>' : '') +
    '</div>';
}

// ── Paper card ─────────────────────────────────────────────────────────────────

// Compact row: journal, preprint, date, relevance pill, admin save slot;
// then title and authors. Summary, abstract, "why this", the surprise score,
// and any full summary sit behind toggles.
function paperCard(p) {
  // Keyword relevance is pipeline data; allowlist it before it becomes a
  // class name and label (Codex SEC-02, 2026-10-13).
  const relRaw = String(p.relevance || 'medium').toLowerCase();
  const rel = KEYWORD_LEVELS.includes(relRaw) ? relRaw : 'medium';
  const shortAuthors = formatAuthors(p.authors);
  const id = paperId(p);

  const doiLink = p.doi
    ? '<a class="pmid-link" href="https://doi.org/' + esc(p.doi) + '" target="_blank" rel="noopener">DOI</a>'
    : (p.pmid
      ? '<a class="pmid-link" href="https://pubmed.ncbi.nlm.nih.gov/' + esc(p.pmid) + '/" target="_blank" rel="noopener">PubMed</a>'
      : '');

  const titleHtml = p.pmid
    ? '<a href="https://pubmed.ncbi.nlm.nih.gov/' + esc(p.pmid) + '/" target="_blank" rel="noopener">' + esc(p.title) + '</a>'
    : (p.doi
      ? '<a href="https://doi.org/' + esc(p.doi) + '" target="_blank" rel="noopener">' + esc(p.title) + '</a>'
      : esc(p.title));

  const dateStr = p.pub_date ? new Date(p.pub_date + 'T00:00:00').toLocaleDateString('en-US', {
    year: 'numeric', month: 'short', day: 'numeric'
  }) : '';

  const hasAiScore = p.sonnet_relevance != null;
  const relevancePill = hasAiScore
    ? '<span class="score-pill relevance-score" title="Relevance to the research profile (1-10)">Relevance ' + Number(p.sonnet_relevance).toFixed(1) + '</span>'
    : '<span class="relevance-badge relevance-' + rel + '">' + rel + '</span>';

  const journalBadge = p.journal ? '<span class="journal-badge">' + esc(p.journal) + '</span>' : '';
  const preprintBadge = p.is_preprint === true ? '<span class="preprint-badge">Preprint</span>' : '';
  const saveSlot = isAdmin ? '<span class="save-slot admin-only">' + saveSlotHtml(p) + '</span>' : '';

  // Toggles
  const toggles = [];
  const panels = [];
  const toggleBtn = (key, label) =>
    '<button class="card-toggle" type="button" data-toggle="' + key + '" data-label="' + label + '" aria-expanded="false">' + label + ' \u25BE</button>';

  if (p.ai_summary || p.sonnet_surprise != null) {
    toggles.push(toggleBtn('summary', 'Summary'));
    panels.push('<div class="summary-text hidden">' +
      (p.ai_summary ? '<p class="paper-body">' + esc(p.ai_summary) + '</p>' : '') +
      (p.sonnet_surprise != null
        ? '<span class="score-pill surprise-score" title="Surprise factor (1-10)">Surprise ' + Number(p.sonnet_surprise).toFixed(1) + '</span>'
        : '') +
      (p.is_wildcard ? '<span class="wildcard-tag">Wild card</span>' : '') +
      '</div>');
  }
  if (p.why_it_matters) {
    toggles.push(toggleBtn('why', 'Why this?'));
    panels.push('<p class="why-text hidden">' + esc(p.why_it_matters) + '</p>');
  }
  if (p.abstract) {
    toggles.push(toggleBtn('abstract', 'Abstract'));
    panels.push('<p class="abstract-text hidden">' + esc(p.abstract) + '</p>');
  }
  if (p.full_summary) {
    toggles.push(toggleBtn('full', 'Full summary'));
    panels.push('<div class="full-text hidden summary-content">' + renderFullSummary(p.full_summary) + '</div>');
  }

  return '<article class="paper-card' + (p.full_summary ? ' has-summary' : '') + '" data-paper-id="' + esc(id) + '" data-batch="' + esc(p.batch || 'legacy') + '">' +
    '<div class="card-provenance">' +
      journalBadge +
      preprintBadge +
      '<span class="card-date">' + dateStr + '</span>' +
      relevancePill +
      saveSlot +
    '</div>' +
    '<h2 class="paper-title">' + titleHtml + '</h2>' +
    '<p class="paper-authors">' + esc(shortAuthors) + '</p>' +
    (toggles.length ? '<div class="card-toggles">' + toggles.join('') + doiLink + '</div>' : '') +
    panels.join('') +
  '</article>';
}

function renderFullSummary(summary) {
  if (typeof summary === 'string') return '<p>' + esc(summary) + '</p>';

  var html = '';
  if (summary.keyFindings) {
    const findings = Array.isArray(summary.keyFindings) ? summary.keyFindings : [summary.keyFindings];
    html += '<h4>Key Findings</h4><ul>' +
      findings.map(function(f) { return '<li>' + esc(f) + '</li>'; }).join('') + '</ul>';
  }
  if (summary.methods) {
    html += '<h4>Methods</h4><p>' + esc(summary.methods) + '</p>';
  }
  if (summary.relevance) {
    html += '<h4>Relevance to Your Work</h4><p>' + esc(summary.relevance) + '</p>';
  }
  if (summary.limitations) {
    html += '<h4>Limitations</h4><p>' + esc(summary.limitations) + '</p>';
  }
  if (summary.notableData) {
    html += '<h4>Notable Data</h4><p>' + esc(summary.notableData) + '</p>';
  }
  return html;
}

function esc(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function formatAuthors(authors) {
  const list = Array.isArray(authors)
    ? authors
    : (typeof authors === 'string' && authors ? authors.split(/,\s*/) : []);
  if (list.length === 0) return '';
  if (list.length <= 4) return list.join(', ');
  return list.slice(0, 3).join(', ') + ', …, ' + list[list.length - 1] +
         ' · ' + list.length + ' authors';
}

function batchSortKey(key) {
  if (key === 'legacy') return '0000-00-00';
  const weekMatch = key.match(/^(\d{4})-W(\d{2})$/);
  if (weekMatch) {
    const jan4 = new Date(parseInt(weekMatch[1]), 0, 4);
    const weekStart = new Date(jan4.getTime() + (parseInt(weekMatch[2]) - 1) * 7 * 86400000);
    return weekStart.toISOString().slice(0, 10);
  }
  return key;
}

function batchChipLabel(key) {
  if (key === 'legacy') return 'Earlier';
  const iso = batchSortKey(key);
  const d = new Date(iso + 'T00:00:00');
  if (isNaN(d.getTime())) return key;
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

// ── Interest-drift suggestions (Living Interests Phase 4) ──────────────────
// Admin only: /api/topic-suggestions returns 401 otherwise, so the public never
// sees a card. At most 2 pending rows, adds before fades. Every string from a
// row is escaped inside lib/topic-card.js (same esc() rules as the cards).

async function loadTopicSuggestions() {
  const section = document.getElementById('topic-suggestions');
  if (!section || typeof TopicCard === 'undefined') return;
  let rows;
  try {
    const res = await fetch('/api/topic-suggestions', { cache: 'no-store' });
    if (!res.ok) return;                       // 401 for non-admin, 5xx: show nothing
    rows = (await res.json()).rows || [];
  } catch (e) {
    return;
  }
  if (!rows.length) { section.classList.add('hidden'); return; }
  section.innerHTML = '<h2 class="topic-suggestions-title">The digest noticed</h2>' +
    rows.map(function(row) { return TopicCard.renderSuggestionCard(row, esc); }).join('');
  section.classList.remove('hidden');

  section.addEventListener('click', async function(e) {
    const btn = e.target.closest('.topic-card-btn');
    if (!btn) return;
    const card = btn.closest('.topic-card');
    const status = card.querySelector('.topic-card-status');
    const buttons = card.querySelectorAll('.topic-card-btn');
    buttons.forEach(function(b) { b.disabled = true; });
    status.textContent = 'Saving\u2026';
    try {
      const res = await fetch('/api/topic-decision', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: card.dataset.id, action: btn.dataset.action, draft_hash: card.dataset.hash })
      });
      const data = await res.json().catch(function() { return {}; });
      if (res.ok) {
        card.querySelector('.topic-card-actions').innerHTML =
          '<span class="topic-card-done">' + esc(TopicCard.decisionText(btn.dataset.action, card.dataset.kind)) + '</span>';
        card.classList.add('topic-card-decided');
      } else if (res.status === 409) {
        card.querySelector('.topic-card-actions').innerHTML =
          '<span class="topic-card-done">Already decided elsewhere (' + esc(data.row && data.row.status) + '). Reload to refresh.</span>';
      } else {
        status.textContent = 'Could not save (' + esc(data.error || res.status) + '). Try again.';
        buttons.forEach(function(b) { b.disabled = false; });
      }
    } catch (err) {
      status.textContent = 'Connection error. Try again.';
      buttons.forEach(function(b) { b.disabled = false; });
    }
  });
}

init().catch(function(err) {
  var el = document.getElementById('papers');
  var p = document.createElement('p');
  p.style.color = 'var(--error)';
  p.style.padding = '2rem';
  p.textContent = 'Failed to load papers: ' + err.message;
  el.textContent = '';
  el.appendChild(p);
});
