// api/_lib/library.js — identifier and state helpers shared by the save and
// library-state routes. Pure functions; no I/O.
//
// Identifier conventions (see frontend/README.md, "Saving a paper"):
//   digest_papers.paper_id  — pipeline slug: DOI with `/`→`_` and `.`→`-`,
//                             else `pmid_<pmid>`.
//   papers.paper_id         — raw PMID if present, else raw DOI.

'use strict';

// Lowercase, strip `https://doi.org/`, `http://dx.doi.org/`, `doi:` prefixes.
function normalizeDoi(doi) {
  if (doi === null || doi === undefined) return null;
  let s = String(doi).trim();
  s = s.replace(/^https?:\/\/(dx\.)?doi\.org\//i, '').replace(/^doi:\s*/i, '');
  s = s.trim().toLowerCase();
  return s || null;
}

// Mirror of research-digest-pipeline/scripts/poll-journals.js slug rule.
// Uses the raw DOI (not normalized) because that is what the pipeline stores.
function digestSlug({ doi, pmid } = {}) {
  if (doi) return String(doi).replace(/\//g, '_').replace(/\./g, '-');
  if (pmid) return `pmid_${pmid}`;
  return null;
}

// Library id for a digest row: raw PMID, else raw DOI, else the slug.
function libraryIdFor(digestRow) {
  return digestRow.pmid || digestRow.doi || digestRow.paper_id || null;
}

// Vault workflow state of a library row. Precedence: imported > queued > saved.
function libraryState(row) {
  if (!row) return null;
  if (row.vault_imported) return 'imported';
  if (row.synced_to_vault) return 'queued';
  return 'saved_unqueued';
}

function getISOWeek(date) {
  const d = new Date(date);
  d.setHours(0, 0, 0, 0);
  d.setDate(d.getDate() + 3 - ((d.getDay() + 6) % 7));
  const week1 = new Date(d.getFullYear(), 0, 4);
  const weekNum =
    1 + Math.round(((d - week1) / 86400000 - 3 + ((week1.getDay() + 6) % 7)) / 7);
  return `${d.getFullYear()}-W${String(weekNum).padStart(2, '0')}`;
}

module.exports = { normalizeDoi, digestSlug, libraryIdFor, libraryState, getISOWeek };
