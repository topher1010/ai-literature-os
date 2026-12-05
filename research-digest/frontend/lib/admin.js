/* ── lib/admin.js — shared admin shell for every page ──
 *
 * Cookie check, login/logout modal, the admin-only /api/library-state
 * snapshot, and the vault-state labels used by both the digest and the
 * curated-picks pages. Plain script; exposes window.DigestAdmin.
 *
 * Identifier conventions (mirrors api/_lib/library.js):
 *   digest_papers.paper_id — pipeline slug (DOI with `/`→`_`, `.`→`-`, else pmid_<pmid>)
 *   papers.paper_id        — raw PMID if present, else raw DOI
 */
(function (global) {
  'use strict';

  const DigestAdmin = {};

  // ── Auth ────────────────────────────────────────────────────────────────

  DigestAdmin.isAdmin = function () {
    return document.cookie.split(';').some(c => c.trim().startsWith('digest-admin='));
  };

  // Adds body.admin-mode and relabels the header button. Every page reloads
  // after login/logout, so this runs once at init.
  DigestAdmin.applyAdminMode = function (isAdmin) {
    const btn = document.getElementById('admin-login-btn');
    if (!isAdmin) return;
    document.body.classList.add('admin-mode');
    if (btn) {
      btn.textContent = 'Logout';
      btn.title = 'Logged in as admin — click to log out';
    }
  };

  // Form-based modal (#login-modal, #login-form, #login-password,
  // #login-cancel, #login-error). Login and logout both reload the page so
  // admin-only data (library state) is fetched fresh.
  DigestAdmin.setupLoginModal = function (isAdmin) {
    const loginBtn = document.getElementById('admin-login-btn');
    const modal = document.getElementById('login-modal');
    const form = document.getElementById('login-form');
    const cancel = document.getElementById('login-cancel');
    const pwInput = document.getElementById('login-password');
    const errEl = document.getElementById('login-error');
    if (!loginBtn || !modal || !form) return;

    const close = () => {
      modal.classList.add('hidden');
      errEl.classList.add('hidden');
      pwInput.value = '';
    };

    loginBtn.addEventListener('click', () => {
      if (isAdmin) {
        document.cookie = 'digest-admin=; expires=Thu, 01 Jan 1970 00:00:00 UTC; path=/';
        fetch('/api/logout', { method: 'POST' }).finally(() => location.reload());
        return;
      }
      modal.classList.remove('hidden');
      pwInput.focus();
    });

    cancel.addEventListener('click', close);
    modal.addEventListener('click', e => { if (e.target === modal) close(); });

    form.addEventListener('submit', async e => {
      e.preventDefault();
      errEl.classList.add('hidden');
      try {
        const res = await fetch('/api/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password: pwInput.value })
        });
        if (res.ok) {
          location.reload();
        } else {
          errEl.textContent = 'Invalid password';
          errEl.classList.remove('hidden');
          pwInput.value = '';
          pwInput.focus();
        }
      } catch {
        errEl.textContent = 'Connection error';
        errEl.classList.remove('hidden');
      }
    });
  };

  // ── Identifiers ─────────────────────────────────────────────────────────

  DigestAdmin.normalizeDoi = function (doi) {
    if (doi === null || doi === undefined) return null;
    let s = String(doi).trim();
    s = s.replace(/^https?:\/\/(dx\.)?doi\.org\//i, '').replace(/^doi:\s*/i, '');
    s = s.trim().toLowerCase();
    return s || null;
  };

  DigestAdmin.digestSlug = function (row) {
    if (!row) return null;
    if (row.doi) return String(row.doi).replace(/\//g, '_').replace(/\./g, '-');
    if (row.pmid) return 'pmid_' + row.pmid;
    return null;
  };

  // The vault importer can fetch full text for PubMed papers and for bioRxiv /
  // medRxiv preprints only. Anything else queues but waits for a PMID.
  DigestAdmin.isImportable = function (row) {
    if (!row) return false;
    if (row.pmid) return true;
    const d = DigestAdmin.normalizeDoi(row.doi);
    return Boolean(d && (d.startsWith('10.1101/') || d.startsWith('10.64898/')));
  };

  // ── Vault state ─────────────────────────────────────────────────────────

  // Precedence: imported, then saved-but-unqueued, then queued-but-unsupported
  // identifier, then queued. `row` is a /api/library-state row (or the /api/save
  // response merged with the paper's pmid/doi).
  DigestAdmin.vaultLabel = function (row) {
    if (!row) return null;
    if (row.vault_imported || row.state === 'imported') {
      return { state: 'imported', label: 'In vault', cls: 'vault-imported' };
    }
    const queued = row.synced_to_vault || row.state === 'queued';
    if (!queued) {
      return { state: 'saved_unqueued', label: 'Saved, not queued', cls: 'vault-unqueued' };
    }
    if (!DigestAdmin.isImportable(row)) {
      return { state: 'queued', label: 'Awaiting PMID', cls: 'vault-awaiting' };
    }
    return { state: 'queued', label: 'Queued for vault', cls: 'vault-queued' };
  };

  // Admin-only snapshot of every library row. Resolves to
  // { rows, map, pendingCount } or null when the request fails — callers must
  // render "state unavailable" on null rather than treating cards as unsaved.
  DigestAdmin.loadLibraryState = async function () {
    try {
      const res = await fetch('/api/library-state', { cache: 'no-store' });
      if (!res.ok) return null;
      const data = await res.json();
      const map = new Map();
      const add = (k, row) => { if (k) map.set(String(k), row); };
      for (const row of data.rows || []) {
        add(row.paper_id, row);
        add(row.pmid, row);
        add(DigestAdmin.normalizeDoi(row.doi), row);
        add(row.digest_paper_id, row);
        if (row.digest_paper_id) add(row.digest_paper_id.toLowerCase(), row);
      }
      const pendingCount = (data.rows || []).filter(r => !r.vault_imported).length;
      return { rows: data.rows || [], map, pendingCount };
    } catch {
      return null;
    }
  };

  // Find the library-state row for a paper from either table.
  DigestAdmin.lookupState = function (state, paper) {
    if (!state || !paper) return null;
    const keys = [
      paper.paper_id,
      paper.pmid,
      DigestAdmin.normalizeDoi(paper.doi),
      DigestAdmin.digestSlug(paper),
      paper.paper_id ? String(paper.paper_id).toLowerCase() : null
    ];
    for (const k of keys) {
      if (k && state.map.has(String(k))) return state.map.get(String(k));
    }
    return null;
  };

  global.DigestAdmin = DigestAdmin;
})(window);
