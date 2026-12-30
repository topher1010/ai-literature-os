# Changelog

## v0.5.0 — 2026-12-30

### Security fix: visitors could change the digest's saved papers

If you run the research digest, paste this into the Supabase SQL editor now:

```sql
REVOKE INSERT, UPDATE, DELETE ON public.public_papers FROM PUBLIC, anon, authenticated;
```

If Supabase answers that `public_papers` does not exist, your database is from the first version of this file; follow the upgrade steps at the top of `schema.sql`.

`schema.sql` did not say who may write to the `public_papers` view and left it to the project's default permissions. In Supabase projects with the older defaults, anyone could add, change and delete saved papers with the key that is in the web page. In projects with the newer defaults (for new projects since May 30, 2026), most pages and the weekly run could not use the database at all.

- **Then run the whole new `schema.sql`.** It can be run again on an existing database and keeps your data. It now starts by removing every permission on each table, view and sequence, and gives visitors reading only and the service key only what the pipeline and the site use. Scripts of your own that use the service key for something else may need a `GRANT`.
- **Look at your saved papers** for entries that you did not add. Nothing records who made a change.
- A test checks that every object in the file has explicit permissions.

### Unpublished manuscripts, your findings, and what is public

- **Unpublished manuscripts:** the instructions for adding them now start with the check whether their text may be sent to OpenRouter and Anthropic, in `ARCHITECTURE.md` and in `/add-papers`, as `docs/responsible-use.md` already asked.
- **`key_findings` that you wrote** are saved to `$NAV_DIR/replaced-notes/`, with the whole note, before tagging replaces them.
- **Corrected statements:** the whole digest site is public, not only the curated picks; macOS is not tested; QMD's `embed --collection` was fixed upstream after the version used here.

### Text that was missing (do this once if your vault is older than December 30, 2026)

**`refetch-fulltext.py --dry-run`, then `refetch-fulltext.py`.** Papers from PubMed Central could lack their introduction, all figure legends and tables. The command fetches them again, saves the old files and keeps your tags and properties. Then run `refetch-fulltext.py --notices` to flag retracted papers. If you never write in your paper notes, also run `refetch-fulltext.py --unedited` once: without it, papers that came from a PDF or a publisher page before this version keep their text, because nothing shows whether you edited it. Changed notes are embedded again, which is billed. If you also need the PaperQA2 rebuild described below, do it after this. See [`vault-pipeline/README.md`](vault-pipeline/README.md#re-fetching-papers-you-already-have).

- **Whole papers.** `jats_text.py` replaces three copies of the converter. It keeps text outside titled sections, legends, tables, boxes and appendices, in order and once. On 135 open-access papers from 12 journals, words kept from the article body went from 83% (Science) and 88% (PNAS) to 100%. Data availability, Cochrane's study tables, and the "Figures" or "Figures and Tables" section at the end of author manuscripts are kept too; other sections at the end are named in a last line.
- **Numbers and equations keep their value.** A reference number is always apart from the word or value before it (`0.05.[36]`, not `0.0536`), powers are marked (`10^-3`), and equations keep their brackets. An equation that has no safe form in one line leaves a line that says so.
- **What you write in a note is never replaced.** If a note holds anything that its source does not account for, even one word, its text is left alone and the note is listed (`KEPT`). See [`vault-pipeline/README.md`](vault-pipeline/README.md#what-happens-to-text-you-wrote-in-a-note).
- **Corrections, retraction notices, comments, replies and supplements** are no longer filed as the paper they are about, and that paper can still be added. A PubMed record is accepted only if its abstract is in the text.
- **Whole abstracts.** `pubmed-helper.py`, which `/critique` and `/science-search` rely on, stopped at the first italic or superscript. In 198 recent abstracts from nine journals, 78 had lost more than a tenth of their words; now none does.
- **Retractions, expressions of concern and corrections** are recorded in the note (`retracted`, `notices`, `publication_types`) and shown by the helper and both skills. Reviews are no longer stored as `type: primary`.
- **PDFs are matched by title, authors and text**, not by the first DOI printed in them. A PDF that does not match stays separate, with a `WARNING`. A PDF with almost no text (a scan) never fills a paper and gets no note; image markers and repeated lines do not count as text. Another PDF under an old file name is a new document.
- **Upgrades compare content.** A new version that lacks a section, a table or half of the old text is refused.
- **Failed lookups are retried** also when the PMC number is known, by the nightly job and by adding the paper again. An error page or an empty reply counts as a failed lookup, not as "no full text".
- **An outage of Europe PMC's full-text service no longer blocks the rest.** Europe PMC is only the backup, so when PMC says that it has no full text, that counts. Before, `refetch-fulltext.py` stopped after five such papers, and papers without open full text came first in the nightly check every night and could take every place in it. An outage of PMC itself still counts as no answer. Being blocked (HTTP 403), an error page, an empty reply and a cut-off reply now do too, also when the nightly checks look up a paper's PMC number or a preprint's published version.
- **If you already ran `refetch-fulltext.py`,** this fetches again only the papers whose figures or tables section was left out (GNU grep and xargs):

  ```bash
  grep -lZiE '^\[Left out from the end of the paper:(.*;)? (figure|table)' "$VAULT_DIR"/*.md | xargs -0 -r refetch-fulltext.py --again
  ```

- **A note that you change while `refetch-fulltext.py` runs** is left alone and done on the next run, also with `--notices`. Before, your change was overwritten, and `--notices` kept no copy.
- **A downloaded file that holds only an abstract** is never used as full text by `refetch-fulltext.py`, whatever put it into the cache.
- **Imports report what is missing.** DOIs in RIS files and `--file` lists are looked up, an accession number counts as a PMID only if the title matches, and `add-paper.py` exits 1 if anything was not found. `convert-vault.py` handles `.PDF` and same-named files in different folders, and exits 1 if a file could not be converted.
- **The duplicate check** gives the kept copy the tags, key findings and properties of the copy it moves, multi-line ones included.
- **An unfinished PaperQA2 `--rebuild`** stays beside the index in use and goes on at the next `--rebuild`. An index that cannot be read is an `ERROR`; it no longer starts a full, billed rebuild by itself.

### Do once if you already run this pipeline

- **Rebuild the PaperQA2 index once:** `paperqa-index.py --rebuild`. Earlier versions left the text of deleted and edited papers in the index, and answers could cite it. The script now removes such text, but in an old index it cannot always tell which text is stale; until you rebuild, it may log an `ERROR` and exit 1. A rebuild embeds every paper again, which is billed to your OpenRouter key. The neighbor file corrects itself on the next `relate-papers.sh` run.
- **Watch the exit code of `sync-vault.sh`.** It now exits 1 when any step failed; it used to exit 0 always.

### Changed behaviour

- `check-duplicates.py --auto-resolve` moves duplicates to `$NAV_DIR/removed-duplicates/` instead of deleting them, and only when no detail conflicts and the file's text is in the copy that stays (at least 80%, with at most 50 three-word runs missing). Everything else is reported as `UNCERTAIN DUPLICATE`, for example a preprint and its published version, a supplement, or a PDF next to a PMC copy. Full text now always beats an abstract, even without a PMID (it takes the PMID over). Placeholder IDs such as `0` or `N/A` are ignored. A run that would move an unusually large share of the vault stops; `--allow-many` overrides, `--dry-run` previews.
- Nightly scripts replace a note through a temporary file, so a full disk or a killed process cannot cut a paper short. A read-only note is left alone.
- Before a script replaces the body of a paper file, it saves the old file to `$NAV_DIR/replaced-notes/` and logs the path. Earlier versions replaced it without a copy, including any notes you had written there. Keep your own notes in a separate file outside `VAULT_DIR`.
- `integrate-paper.sh` keeps the tags you added yourself and handles tags in any form. Earlier versions replaced them, and left invalid YAML when they were a block list, as Obsidian writes them; look for `tags: [...]` followed by stray `- item` lines. It now needs PyYAML (in `requirements.txt`) and leaves a note with invalid frontmatter alone.
- `add-paper.py` never overwrites an existing note when several papers get the same generated file name; it adds `-2`, `-3` and so on.
- `convert-vault.py` and `add-paper.py` read a paper's whole header when they check whether it is abstract-only. They read about the first 4,000 characters before, so a paper with a long header was missed, and its PDF became a second file.
- Entries you add to `related_papers` keep their quotes when a header is rewritten, so links and entries starting with `@`, `[` or `#` stay valid.
- `sync-vault.sh --dry-run` and `enrich-paper.py --dry-run` no longer change or delete paper files. `enrich-paper.py` leaves a note unchanged when PubMed gave no usable answer, instead of marking it `failed`, and skips a file it cannot read instead of stopping.
- `sync-vault.sh` writes one `ERROR` line per failed step, and `paperqa-index.py` exits 1 when any paper could not be indexed. The health collector lists every `ERROR` line of the latest run.
- `paperqa-index.py` removes deleted papers and outdated versions. `indexed-files.json` now stores the body hash and the document key per paper; old files are read as before.
- `relate-papers.sh` recomputes every entry on each run. `--force` now means "overwrite even if the result is much smaller than the existing file".
- The setup demo uses three checked open-access papers and builds the PaperQA2 index.

## v0.4.0 — 2026-12-05

Seven months of fixes from the running system, ported back. The README is reorganized around three parts: the Science Vault, the intake pipeline (with the research digest as one of three ways in), and grounded thinking. Scheduled LLM steps now hold no tools, full text only moves up a fixed ladder, research digest topics are data with a monthly drift check, and the librarian runs unattended without a shell.

### Breaking or behaviour-changing (if you forked v0.3.0)

- **Load the env file with `set -a`.** `.env.example` uses plain `VAR=value` lines, which a bare `source` does not export, so Python scripts started from a shell saw nothing. The shipped shell scripts now load it with `set -a`; do the same in your shell rc and any wrappers of your own: `set -a; source ~/.config/ai-literature-os.env; set +a`.
- **Re-apply the QMD patch.** `store.ts.patched` gained a document upsert. Copy it over your QMD checkout's `src/store.ts` again (setup Step 3). Without it, a file deleted and re-created at the same path aborts every `qmd update`.
- **Cluster soft-membership default is now 50.** `cluster-vault-graph.py --percentile` went from 80 to 50, and `SOFT_PERCENTILE` in `sync-vault.sh` from 60 to 50. Lower tightens the related lists. Cluster files change on the first run.
- **Deep summaries retired.** `generate-summary.py` is removed, and `sync-vault.sh` no longer has a summary step. The digest's `process-summary-queue.js`, `summarize-papers.js`, `refetch-abstracts.js` and `prompts/full-summary-prompt.example.txt` are removed. The frontend's `/api/feedback` and `/api/update-paper` now return 410.
- **Digest topics moved to `config/topics.json`.** `prompts/scoring-prompt.example.txt` and `pubmed_searches` in `journals-config.json` are gone; the paper-scoring prompt and the topic searches are built from `topics.json` (copy `topics.example.json`). Move your searches and scoring-prompt focus areas into it: a `journals-config.json` that still has `pubmed_searches` stops the run with an error. `poll-journals.js --commit` also refuses to run on the shipped example topics.
- **Digest selection uses relevance alone.** The surprise-driven wildcard slot and its `DIGEST_WILDCARD_*` settings are removed.
- **Digest schema.** `schema.sql` was rebuilt from every migration: new tables `dismissed_batches`, `flagged_grants`, `save_events` and `topic_suggestions`, a `public_papers` view, unique indexes on `papers` PMID and `lower(doi)`, and new columns on `papers` and `digest_papers`. The upgrade steps are in the header of `schema.sql`. The rebuilt file has not yet been run against a fresh database.
- **Digest cron.** The four separate digest lines are replaced by `bin/research-digest.sh` (weekly), plus `bin/interest-drift.sh` and `bin/digest-qc.sh`. Run folders are named `runs/<YYYYMMDDTHHMMSS>/` and pruned after 56 days.
- **Librarian cron.** Replace the `claude -p "run the vault-librarian agent"` line with `0 4 * * 2,5 $REPO/claude-code-agents/run-vault-librarian.sh` (no redirect). Reports go to `$REPORT_DIR` (default `$NAV_DIR/health-reports`).
- **Frontend routes.** `/` is now Curated picks, the weekly digest moved to `/digest`, and `/library` redirects to `/`.
- **`add-paper.py` exits 1** when any import fails, and treats positional DOIs and URLs as identifiers to resolve. Scripts that call it should check the exit code.
- **New Python dependencies:** `scikit-learn`, `beautifulsoup4`, `defusedxml`; the `paper-qa` upper bound is removed. Re-run `pip install -r vault-pipeline/requirements.txt`.
- **`.env.example`** is regrouped and every optional variable is commented out with its default. `UNPAYWALL_EMAIL` is removed (nothing read it). `RESEARCHER_PROFILE` and `SUPABASE_ANON_KEY` are removed with `generate-summary.py`.

### vault-pipeline

- Full-text ladder in `fulltext_tier.py`: abstract-only < PDF < publisher HTML < JATS. Intake, dedup and the upgraders consult it, and text only moves up. New `enrichment_status` values `epmc` and `publisher-html`.
- Europe PMC is used to discover PMCIDs PubMed has not linked yet; text comes from NCBI with Europe PMC as a backup.
- `add-paper.py`: DOIs and PubMed or doi.org URLs as positional arguments; `--html URL [--doi] [--selector]` for open publisher pages behind a quality gate and a tier guard; `--via LABEL`; retries with backoff and a `LOOKUP FAILED` summary line; `--biorxiv` upgrades an abstract-only stub in place.
- `extract-mhtml.py` ingests a page saved from a browser as `publisher-html`.
- `upgrade-stubs.py` phase 3 replaces publisher HTML with JATS when it appears. `check-duplicates.py` keeps the higher full-text tier, and dedup runs twice (before and after enrichment).
- Sidecars in `$NAV_DIR`: `_added-dates.json`, written at intake (`added_dates.py`, `added-dates-backfill.py`), and `_organism-facet.json`, on demand (`extract-organism.py`).
- `upgrade-preprints.py` and `upgrade-stubs.py` take the least recently checked papers for each `--batch N` run instead of the first N by file name, which left every paper past the first N unchecked forever. Check times live in a new sidecar, `_last-checked.json` (`last_checked.py`); a check that failed on a network error is not recorded, so it is retried first. A read timeout in `upgrade-preprints.py` no longer ends the run.
- One frontmatter field writer, `frontmatter_yaml.py`, shared by `add-paper.py`, `enrich-paper.py`, `enrich-llm.py`, `upgrade-stubs.py` and `upgrade-preprints.py`. The older copies escaped only double quotes, so a comma in an author or MeSH term split the list and a backslash made an invalid or wrong YAML escape. Simple values are written bare exactly as before; anything else is JSON-quoted. Tags are always written as a double-quoted list (three scripts wrote Python list syntax).
- `add-paper.py --html` treats the page as untrusted. Meta-tag values are checked before they reach the file name or frontmatter (digits-only PMID, DOI shape, four-digit year, one line), the output path must sit inside `$VAULT_DIR`, notes are matched on their frontmatter `doi:` only (a reference list holds other papers' DOIs), and a DOI read from the page replaces an existing note only when the URL or the page title confirms it; otherwise the script refuses and asks for `--doi`.
- `sync-vault.sh`: a new step retries JATS for up to 5 abstract-only preprint stubs a night (DOIs read from frontmatter and shape-checked); `embed` runs only if `update` succeeded; never a forced re-embed.
- Every nightly `claude -p` call (`enrich-llm.py`, `integrate-paper.sh`, cluster labelling) runs with zero tools and wraps paper text in untrusted-content markers. `integrate-paper.sh` passes the model's JSON to its patcher by file; the patcher and `enrich-llm.py` validate each field before writing frontmatter. `claude_cli.py` and `resolve-claude.sh` find the binary under cron, set `DISABLE_AUTOUPDATER=1` and retry once.
- `qmd-openrouter.sh`: optional memory cap with `QMD_MEM_MAX`.
- PaperQA2 defaults to `openrouter/anthropic/claude-sonnet-5.5`, with an optional dedicated key, `OPENROUTER_API_KEY_PAPERQA`.
- New optional env vars: `ADDED_DATES_FILE`, `QMD_MEM_MAX`, `NCBI_API_KEY`, `INTEGRATE_MODEL`, `VENV_PYTHON`, `QMD_COLLECTION`, `QMD_INDEX`, `EMBEDDING_DIMS`, `LEIDEN_RESOLUTION`, `SOFT_PERCENTILE`, `PQA_LLM`, `PQA_SUMMARY_LLM`, `PQA_EMBEDDING_MODEL`, `DOCLING_BIN`. `CLAUDE_BIN` is now optional.

### research-digest

- Topics as data: `config/topics.json`, validated fail-closed by `topics.js`, changed only by `topic-apply.js` (`add`, `edit`, `fade`, `retire`, `reactivate`), checked first by `topic-check.js`.
- Living Interests: `interest-drift.js` runs monthly, compares what you added to the vault with your topics, and proposes topics as suggestion cards on the digest page. An accepted card is applied by Step 0 of the next weekly run, before polling.
- New scripts: `digest-qc.js` (weekly QC), `digest-stats.js` (read-only stats), `retry-queue.js`, `notify.js` (`DIGEST_ALERT_CMD`), `claude-p-args.js` (zero-tool flags for every `claude -p` call), and the `bin/` wrappers.
- `poll-journals.js`: bioRxiv now pages through every record (it had seen about 1% of preprints), PubMed windows on Entrez date, and `--since` and `--only` for backfills. `poll-grants.js` detects new awards (`new_awards_only`).
- Frontend: a `/digest` page with one-click Save and "Done reviewing", Curated picks at `/`, grant flags, the topic suggestion card, and API routes `save`, `library-state`, `dismiss-batch`, `flag-grant`, `topic-suggestions` and `topic-decision`.
- New env vars: `DIGEST_ENV_FILE`, `NODE_BIN`, `DIGEST_TOPICS_FILE`, `DIGEST_JOURNALS_CONFIG`, `DIGEST_EMPTY_MCP_CONFIG`, `DIGEST_MODEL`, `DIGEST_EFFORT`, `DIGEST_GRANT_RELEVANCE_THRESHOLD`, `DIGEST_ALERT_CMD`, `DIGEST_TZ`, `DIGEST_RUN_WEEKDAY`, `DIGEST_RETENTION_DAYS`, `TOPIC_SUGGESTIONS_ENV`, `DIGEST_ADDED_DATES`, `DIGEST_ADDED_DATES_REPAIR_CMD`.
- Tests: 155 in `pipeline/` and 95 in `frontend/`, no network.

### claude-code-skills

- Six skills: new `/new-topic` adds, fades or retires a digest topic through `topic-check.js` and `topic-apply.js`.
- `/consensus-check` Step 4 called a PubMed MCP tool that never existed; all skills now use `pubmed-helper.py`.
- `/add-papers` documents the publisher-HTML and saved-page routes and the `LOOKUP FAILED` line.

### claude-code-agents

- The vault librarian has two modes in one file. Interactive runs use the shell. Unattended runs (`run-vault-librarian.sh`) have no shell, web or MCP servers and read a facts file written by `vault-health-collect.sh`; the wrapper writes a status file under `~/.local/state/ai-literature-os/cron-health/` and exits non-zero on failure.
- The report gains core versus total cluster size and a DIFFUSE flag (total/core of 3 or more; the fix is a lower `--percentile`), `[NEW]` / `[RE-FLAG]` / `[KNOWN COSMETIC]` tags tied to your fix log, and PaperQA2 index cruft measured as KB per paper.
- New env vars: `REPORT_DIR`, `FIX_LOG`, `LIBRARIAN_STATE_DIR`, `LIBRARIAN_MODEL`, `LIBRARIAN_VSEARCH_QUERY`, `PQA_BASELINE_KB_PER_PAPER`, `OTHER_EMBED_LOG`, `DIGEST_RUNS_DIR`.

### Docs

- New: [`docs/unattended-claude.md`](docs/unattended-claude.md) (Pattern Z, zero tools; Pattern R, restricted allowlist), [`docs/examples/claude-p-lint.sh`](docs/examples/claude-p-lint.sh), and [`docs/lessons-learned.md`](docs/lessons-learned.md).
- README reorganized around the three parts, with diagrams in `docs/img/`. `ARCHITECTURE.md`, setup, customization, the crontab and `.env.example` brought up to date with the code.

## v0.3.0 — 2026-05-18

Two new Claude Code skills shipped: `/critique` (adversarial review of a draft) and `/consensus-check` (optional, Consensus.app integration for claim-defensibility checking). The pair is independent; either can be installed alone.

- **`claude-code-skills/critique/`** — read-only adversarial reviewer for a science document. Takes a doc path, mechanically verifies every PMID against PubMed, and triages claims against eight failure modes: `wrong_pmid`, `single_source_contrarian`, `single_paper_synthesis`, `cross_domain_leap`, `exceeds_cited_evidence`, `coverage_gap`, `abstract_vs_fulltext`, `confidence_without_convergence`. Returns a structured concerns list with severity, confidence, and dismissable-conditions. ~10–15 Phase-2 tool calls beyond mandatory PMID fetches.
- **`claude-code-skills/consensus-check/`** — optional, vendor-dependent. Queries Consensus.app's MCP server (200M+ peer-reviewed papers) for one claim per invocation. Targeted at claim-defensibility checking during grant prose drafting. Explicit-invocation-only by design (configurable in frontmatter if you prefer different defaults). Quota tracked in `${CLAUDE_STATE_DIR:-~/.claude/state}/consensus-quota.json` with monthly auto-reset; defaults match the free MCP tier (30/month, warn at 24).
- **`docs/setup.md`** — new Step 8b walks through Consensus.app integration: account signup, MCP server registration, OAuth (with notes on the SSH-headless gotcha and the VS Code Remote-SSH workaround), quota state file, allowlist entry.
- **`claude-code-skills/README.md`** — updated to five skills with a Public Maturity table that names external dependencies per skill, plus documentation of the optional `/critique` → `/consensus-check` chaining pattern (three of eight failure modes benefit; the other five don't).
- **README.md** — updated `claude-code-skills/` row in the components table to reflect the new skills and the vendor dependency on `/consensus-check`.

## v0.2.0 — 2026-05-05

Nightly-cron hardening pass. Four production failures backstopped at the source, with defense-in-depth checks in the nightly chain and the librarian sweep.

- **store.ts.patched**: refuses to silently drop a populated `vectors_vec` on dim-mismatch (override with `QMD_ALLOW_VEC_RECREATE=1`). UNIQUE-handler regex broadened to match all sqlite-vec versions.
- **sync-vault.sh**: new Step 1d′ (second dedup pass after LLM title correction) and Step 2a (row-count parity + per-hash seq-gap detection).
- **cluster-vault-graph.py**: `build_knn_graph()` early-return for n<2.
- **enrich-paper.py**: `enrich_file()` no longer stamps `enrichment_status: failed` on `status: in-press` papers.
- **relate-papers.sh**: refuse-to-overwrite guard preserves an existing sidecar when the new computation is implausibly small.
- **vault-librarian.md**: section 6b — percentage-based parity thresholds and per-hash seq-gap detection protocol.
- **check-duplicates.py**: removed dead `--new-only` flag.
- **README.md**: restructured opening, dropped blockquote callouts, added upstream-OSS section, author bio.

## v0.1.0 — initial public release

Reference implementation. Vault pipeline, research digest, Claude Code skills, vault-librarian agent, scientific-identity template, example crontab, setup and customization docs.
