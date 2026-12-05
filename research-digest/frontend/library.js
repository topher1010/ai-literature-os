/* ── Curated picks — library.js (home page, /) ──
 *
 * Public view of the saved library (public_papers view, anon key), newest
 * first, grouped by the month a paper was saved. Default window: the last
 * 90 days, with "Show older" paging below it. Vault badges are public (from
 * the view); the admin "Pending vault" filter uses /api/library-state.
 */

// Old root links to a week (`/#batch-2026-10-11`) belong to the digest now.
if (location.hash && location.hash.startsWith('#batch-')) {
  location.replace('/digest' + location.hash);
}

const SUPABASE_URL = 'YOUR_SUPABASE_URL';
const SUPABASE_ANON_KEY = 'YOUR_SUPABASE_ANON_KEY';

const WINDOW_KEY = 'library.windowDays';
const DEFAULT_WINDOW_DAYS = 90;
const OLDER_PAGE = 50;
const PAGE_SIZE = 1000;

let windowDays = DEFAULT_WINDOW_DAYS;
let recentPapers = [];     // selected_date within the window
let olderPapers = [];      // appended by "Show older"
let olderOffset = 0;
let olderExhausted = false;
let olderLoading = false;

let isAdmin = false;
let libraryState = null;       // { rows, map, pendingCount } or null
let libraryStateFailed = false;
let pendingOnly = false;       // admin "Pending vault" filter
let allForPending = null;      // every public_papers row, loaded lazily for the pending view

// ── Helpers ──────────────────────────────────────────────────
function esc(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function paperId(p) {
  return p.paper_id || p.pmid || p.doi || '';
}

function formatDate(iso) {
  if (!iso) return '';
  const d = iso.length === 10 ? new Date(iso + 'T00:00:00') : new Date(iso);
  if (isNaN(d.getTime())) return '';
  return d.toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' });
}

function monthKey(iso) {
  if (!iso) return 'earlier';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return 'earlier';
  return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0');
}

function monthLabel(key) {
  if (key === 'earlier') return 'Earlier';
  const [y, m] = key.split('-').map(Number);
  return 'Saved ' + new Date(y, m - 1, 1).toLocaleDateString('en-US', { month: 'long', year: 'numeric' });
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

// The pipeline wrote every why_it_matters with a fixed "Why this matters to
// you:" lead-in. Rendered as a lab-facing label; the stored text is untouched.
function renderWhy(text) {
  const m = String(text).match(/^\s*why this matters to you\s*:?\s*/i);
  const body = m ? String(text).slice(m[0].length) : String(text);
  return '<strong>Relevance to the lab:</strong> ' + esc(body);
}

function readWindowDays() {
  try {
    const v = parseInt(localStorage.getItem(WINDOW_KEY), 10);
    if (Number.isFinite(v) && v > 0) return v;
    localStorage.setItem(WINDOW_KEY, String(DEFAULT_WINDOW_DAYS));
  } catch { /* storage unavailable */ }
  return DEFAULT_WINDOW_DAYS;
}

// Local midnight `windowDays` ago, recomputed on every visit.
function windowCutoff() {
  const d = new Date();
  d.setHours(0, 0, 0, 0);
  d.setDate(d.getDate() - windowDays);
  return d;
}

// ── Load ─────────────────────────────────────────────────────
async function fetchRows(query, from, to) {
  const res = await fetch(SUPABASE_URL + '/rest/v1/public_papers?' + query, {
    headers: {
      'apikey': SUPABASE_ANON_KEY,
      'Authorization': 'Bearer ' + SUPABASE_ANON_KEY,
      'Range-Unit': 'items',
      'Range': from + '-' + to
    }
  });
  if (res.status === 416) return [];
  if (!res.ok) throw new Error('public_papers request failed: ' + res.status);
  return res.json();
}

async function fetchAll(query) {
  const rows = [];
  for (let page = 0; page < 20; page++) {
    const from = rows.length;
    const batch = await fetchRows(query, from, from + PAGE_SIZE - 1);
    if (!batch.length) break;
    rows.push(...batch);
    if (batch.length < PAGE_SIZE) break;
  }
  return rows;
}

const ORDER = '&order=selected_date.desc.nullslast,paper_id.asc';

async function loadRecent() {
  const iso = windowCutoff().toISOString();
  return fetchAll('select=*&selected_date=gte.' + encodeURIComponent(iso) + ORDER);
}

async function loadOlderPage() {
  const iso = windowCutoff().toISOString();
  const query = 'select=*&or=' +
    encodeURIComponent('(selected_date.lt.' + iso + ',selected_date.is.null)') + ORDER;
  return fetchRows(query, olderOffset, olderOffset + OLDER_PAGE - 1);
}

async function loadAllForPending() {
  if (!allForPending) allForPending = await fetchAll('select=*' + ORDER);
  return allForPending;
}

// ── Vault state (admin) ──────────────────────────────────────
function stateRowFor(p) {
  if (!libraryState) return null;
  return DigestAdmin.lookupState(libraryState, p);
}

function isPending(p) {
  if (p.vault_imported !== undefined && p.vault_imported !== null) return !p.vault_imported;
  const row = stateRowFor(p);
  return row ? !row.vault_imported : false;
}

// ── Render ───────────────────────────────────────────────────
function visiblePapers() {
  if (pendingOnly && allForPending) return allForPending.filter(isPending);
  return recentPapers.concat(olderPapers);
}

function renderMeta() {
  const el = document.getElementById('meta');
  const chips = [];
  if (pendingOnly) {
    const n = libraryState ? libraryState.pendingCount : null;
    chips.push(n == null ? 'Pending vault' : n + ' pending vault');
  } else {
    chips.push(recentPapers.length + ' saved in the last ' + windowDays + ' days');
    if (olderPapers.length) chips.push('+ ' + olderPapers.length + ' older');
  }
  el.innerHTML = chips.map(c => '<span class="stat-chip">' + esc(c) + '</span>').join('');

  const pc = document.getElementById('pending-count');
  if (pc) {
    if (libraryStateFailed) pc.textContent = '(state unavailable)';
    else if (libraryState) pc.textContent = '(' + libraryState.pendingCount + ')';
    else pc.textContent = '';
  }
}

function renderAll() {
  const container = document.getElementById('papers');
  const papers = visiblePapers();
  renderMeta();

  const olderWrap = document.getElementById('show-older-wrap');
  olderWrap.classList.toggle('hidden', pendingOnly);
  updateOlderButton();

  if (papers.length === 0) {
    let msg;
    if (pendingOnly) {
      msg = libraryStateFailed
        ? 'Library state is unavailable, so pending papers cannot be shown.'
        : 'Nothing pending — every saved paper is in the vault.';
    } else if (olderExhausted) {
      msg = 'No papers saved yet. Pick papers from the <a href="/digest">weekly digest</a>.';
    } else {
      msg = 'Nothing saved in the last ' + windowDays + ' days.';
    }
    container.innerHTML = '<div class="empty-state">' + msg + '</div>';
    return;
  }

  // Group by month saved, newest first (rows arrive sorted that way).
  const groups = [];
  const index = {};
  for (const p of papers) {
    const key = monthKey(p.selected_date);
    if (!(key in index)) {
      index[key] = groups.length;
      groups.push({ key, papers: [] });
    }
    groups[index[key]].papers.push(p);
  }

  container.innerHTML = groups.map(g =>
    '<div class="batch-header" id="month-' + esc(g.key) + '">' +
      '<div class="batch-info">' +
        '<h2 class="batch-title">' + esc(monthLabel(g.key)) + '</h2>' +
        '<span class="batch-count">' + g.papers.length + (g.papers.length === 1 ? ' paper' : ' papers') + '</span>' +
      '</div>' +
    '</div>' +
    g.papers.map(renderCard).join('')
  ).join('');
}

function updateOlderButton() {
  const btn = document.getElementById('show-older');
  if (!btn) return;
  if (olderLoading) {
    btn.disabled = true;
    btn.textContent = 'Loading…';
  } else if (olderExhausted) {
    btn.disabled = true;
    btn.textContent = olderPapers.length ? 'No more papers' : 'No older papers';
  } else {
    btn.disabled = false;
    btn.textContent = 'Show older';
  }
}

// Vault state is public: synced_to_vault and vault_imported come from the
// public_papers view (widened 2026-10-12). Admin adds the "Summary paused"
// note; the admin-only /api/library-state snapshot only feeds the pending
// filter and its count.
function vaultSlotHtml(p) {
  const v = DigestAdmin.vaultLabel({
    synced_to_vault: p.synced_to_vault,
    vault_imported: p.vault_imported,
    pmid: p.pmid,
    doi: p.doi
  });
  const badge = v ? '<span class="vault-badge ' + v.cls + '">' + v.label + '</span>' : '';
  const paused = (isAdmin && p.wants_deep_summary && !p.full_text_summary)
    ? '<span class="summary-paused admin-only" title="Full-text summaries are paused">Summary paused</span>'
    : '';
  return '<span class="vault-slot">' + badge + paused + '</span>';
}

function renderCard(p) {
  const id = esc(paperId(p));

  const titleHref = p.pmid
    ? 'https://pubmed.ncbi.nlm.nih.gov/' + esc(p.pmid) + '/'
    : (p.doi ? 'https://doi.org/' + esc(p.doi) : null);
  const titleHtml = titleHref
    ? '<a href="' + titleHref + '" target="_blank" rel="noopener">' + esc(p.title) + '</a>'
    : esc(p.title);

  const idTag = p.pmid
    ? '<span class="id-tag">PMID ' + esc(p.pmid) + '</span>'
    : (p.doi ? '<span class="id-tag">DOI ' + esc(p.doi) + '</span>' : '');

  const relevancePill = (p.relevance_score != null)
    ? '<span class="score-pill relevance-score score-pill-sm" title="Relevance to the research profile (1-10)">Relevance ' + Number(p.relevance_score).toFixed(1) + '</span>'
    : '';

  const toggles = [];
  const panels = [];
  const toggleBtn = (key, label) =>
    '<button class="card-toggle" type="button" data-toggle="' + key + '" data-label="' + label + '" aria-expanded="false">' + label + ' ▾</button>';

  if (p.abstract) {
    toggles.push(toggleBtn('abstract', 'Abstract'));
    panels.push('<p class="abstract-text hidden">' + esc(p.abstract) + '</p>');
  }
  // full_text_summary is HTML built by the pipeline from a fixed tag allowlist.
  // sanitize() strips anything outside that allowlist and drops all attributes —
  // defense-in-depth so a pipeline regression can't inject script tags here.
  if (p.full_text_summary) {
    toggles.push(toggleBtn('full', 'Full-text summary'));
    panels.push('<div class="full-text hidden summary-content fts-content">' + sanitize(p.full_text_summary) + '</div>');
  }

  return '<article class="paper-card" data-paper-id="' + id + '">' +
    '<div class="card-provenance">' +
      (p.journal ? '<span class="journal-badge">' + esc(p.journal) + '</span>' : '') +
      (p.pub_date ? '<span class="card-date">Published ' + esc(formatDate(p.pub_date)) + '</span>' : '') +
      relevancePill +
      '<span class="card-date card-saved">Saved ' + esc(formatDate(p.selected_date)) + '</span>' +
      vaultSlotHtml(p) +
    '</div>' +
    '<h2 class="paper-title">' + titleHtml + '</h2>' +
    '<p class="paper-authors">' + esc(formatAuthors(p.authors)) + (idTag ? ' &middot; ' + idTag : '') + '</p>' +
    (p.ai_summary ? '<p class="ai-summary">' + esc(p.ai_summary) + '</p>' : '') +
    (p.why_it_matters ? '<p class="why-it-matters">' + renderWhy(p.why_it_matters) + '</p>' : '') +
    (toggles.length ? '<div class="card-toggles">' + toggles.join('') + '</div>' : '') +
    panels.join('') +
  '</article>';
}

// ── Actions ───────────────────────────────────────────────────
async function showOlder() {
  if (olderLoading || olderExhausted) return;
  olderLoading = true;
  updateOlderButton();
  try {
    const rows = await loadOlderPage();
    olderOffset += rows.length;
    olderPapers = olderPapers.concat(rows);
    if (rows.length < OLDER_PAGE) olderExhausted = true;
    renderAll();
  } catch (err) {
    console.error('Show older failed:', err);
    olderLoading = false;
    const btn = document.getElementById('show-older');
    btn.disabled = false;
    btn.textContent = 'Error — try again';
    return;
  }
  olderLoading = false;
  updateOlderButton();
}

async function togglePending(on) {
  pendingOnly = on;
  if (on) {
    document.getElementById('papers').innerHTML = '<div class="empty-state">Loading…</div>';
    try {
      await loadAllForPending();
    } catch (err) {
      document.getElementById('papers').innerHTML =
        '<div class="empty-state">Error loading papers: ' + esc(err.message) + '</div>';
      return;
    }
  }
  renderAll();
}

// ── Init ──────────────────────────────────────────────────────
async function init() {
  isAdmin = DigestAdmin.isAdmin();
  DigestAdmin.applyAdminMode(isAdmin);
  DigestAdmin.setupLoginModal(isAdmin);
  windowDays = readWindowDays();

  const container = document.getElementById('papers');

  // Delegated handlers, bound once.
  container.addEventListener('click', e => {
    const toggle = e.target.closest('[data-toggle]');
    if (toggle) {
      const card = toggle.closest('.paper-card');
      const target = card && card.querySelector('.' + toggle.dataset.toggle + '-text');
      if (!target) return;
      const isHidden = target.classList.toggle('hidden');
      toggle.setAttribute('aria-expanded', isHidden ? 'false' : 'true');
      toggle.textContent = toggle.dataset.label + (isHidden ? ' ▾' : ' ▴');
      return;
    }
  });

  document.getElementById('show-older').addEventListener('click', showOlder);

  const pendingToggle = document.getElementById('pending-toggle');
  if (pendingToggle) {
    pendingToggle.addEventListener('change', e => togglePending(e.target.checked));
  }

  const [recent, state] = await Promise.all([
    loadRecent(),
    isAdmin ? DigestAdmin.loadLibraryState() : Promise.resolve(null)
  ]);
  recentPapers = recent;
  libraryState = state;
  libraryStateFailed = isAdmin && !state;
  renderAll();
}

init().catch(err => {
  document.getElementById('papers').innerHTML =
    '<div class="empty-state" style="color:var(--error)">Error loading papers: ' + esc(err.message) + '</div>';
});
