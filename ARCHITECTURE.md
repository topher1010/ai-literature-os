# Architecture

Technical reference. Read it once before running anything: the pipeline has hard rules, and breaking them causes hash-churn re-embedding that costs real money.

## System diagram

<img src="docs/img/architecture.svg" alt="Architecture diagram in three bands. Intake pipeline: PDF conversion (convert-vault.py, PDF or DOCX from the source folder converted with Docling), /add-papers (run during an interactive session: add-paper.py by PMID, DOI or bioRxiv URL, publisher pages with --html, saved pages with extract-mhtml.py), and the weekly research digest (bin/research-digest.sh running topic-apply.js, poll-journals.js, poll-grants.js and score-with-claude.js, then Supabase and the digest page; papers saved there reach add-paper.py only through your own importer, and a monthly interest-drift.js turns your recent adds into topic cards). The first two feed the nightly sync-vault.sh chain: enrich (convert-vault.py, check-duplicates.py, enrich-paper.py, enrich-llm.py, upgrade-stubs.py, upgrade-preprints.py), tag with a zero-tool LLM (integrate-paper.sh), embed (qmd-openrouter.sh), and cluster and index (relate-papers.sh, cluster-vault-graph.py, generate-index.py, paperqa-index.py). Science Vault: $VAULT_DIR holds one markdown file per paper with a full-text ladder that only moves up; $NAV_DIR holds derived files QMD never indexes (topic maps, paper neighbors, the index, the date-added and organism sidecars, the PaperQA2 index) and feeds recent adds and topic maps to the monthly drift job. Grounded thinking: the skills read both directories: /science-search (QMD, then topic maps and neighbors, pubmed-helper.py), /deep-synthesis (PaperQA2 over paperqa-index/), /critique with an optional /consensus-check, brainstorming from _index.md and topic maps, and /new-topic. The vault librarian (run-vault-librarian.sh, vault-health-collect.sh, vault-librarian.md) watches the nightly run and writes a dated report on Tuesdays and Fridays; a separate agent (OpenClaw, not included) reads each report and alerts you to problems." width="100%">

In words, for readers who cannot see the image:

1. **Intake.** Papers arrive three ways: the weekly research digest (discovery; you save papers on its web page), `add-paper.py` (PMIDs, DOIs, URLs, bioRxiv, publisher HTML; used by `/add-papers`), and PDFs dropped into `$SOURCE_DIR`.
2. **Nightly chain.** `sync-vault.sh` converts, deduplicates, enriches, upgrades full text, tags, re-embeds, relates, clusters and re-indexes. LLM steps run `claude -p` with zero tools.
3. **Stores.** Paper markdown goes to `$VAULT_DIR`. Derived files (index, topic clusters, sidecars, the PaperQA2 index) go to `$NAV_DIR`. These two directories are the durable artifacts; everything else can be rebuilt.
4. **Search and synthesis.** QMD (keyword and vector) indexes the paper files in `$VAULT_DIR`; PaperQA2 (passage-cited synthesis) keeps its index in `$NAV_DIR` by default. The skills read both stores.
5. **Health.** The vault librarian audits the pipeline twice a week and writes a report to `$REPORT_DIR`.
6. **Feedback.** The digest's monthly drift check reads what you added to the vault and its topic clusters, and proposes new digest topics on the digest page.

The research digest is optional; the vault pipeline and search stack work without it.

## Design principles

1. **The vault is the durable artifact.** Plain markdown files with YAML frontmatter: readable by people and LLMs, greppable, diffable, portable across tools.
2. **Derived data lives next to the vault, not in it.** Topic clusters, indexes, neighbor and date sidecars, caches: all in `$NAV_DIR`, which the search stack does not index. Mixing derived data into the vault causes hash churn.
3. **LLMs handle triage, summarization, recall and connection-finding. Scientists own interpretation.**
4. **Pull-based retrieval, not preloading.** A session loads only what the question needs. `_index.md` and the `_topic-*.md` files let an LLM orient without reading every paper.
5. **Two search tools, not one.** [QMD](https://github.com/tobi/qmd) for fast keyword and vector search (about 30 ms and 2 s). [PaperQA2](https://github.com/Future-House/paper-qa) for slow synthesis with passage-level citations (30 to 60 s).
6. **Scripts do the I/O, the model does the reasoning.** A script stages the input, the model returns JSON or one report, and a script validates and writes the result. Scheduled LLM steps hold no tools they do not need (see [Scheduled LLM steps](#scheduled-llm-steps)).

## The vault

Plain markdown, one file per paper, in `$VAULT_DIR`. Each file has YAML frontmatter:

```yaml
---
title: "..."
authors: ["...", "..."]
year: 2024
journal: "..."
pmid: 12345678
pmcid: PMC1234567
doi: 10.xxxx/yyyy
type: primary | review | preprint | editorial | letter | ...   # from PubMed's publication types
publication_types: [...]   # as PubMed lists them
retracted: true       # only when PubMed says so
notices: [...]        # retraction, expression of concern, correction; only when there is one
subtopics: [...]      # MeSH-derived
tags: [...]           # LLM-assigned factual descriptors
key_findings: [...]   # 3-5 bullet points, LLM-extracted
status: in-review | preprint | in-press | (omitted)
enrichment_status: pmcid | epmc | biorxiv | publisher-html | pubmed | llm | abstract-only | failed
integrated: YYYY-MM-DD
full_text: true | false
---

[paper body, converted from PDF, publisher HTML or JATS XML]
```

`pubmed_record.py` reads every PubMed record, for the scripts and for `pubmed-helper.py`. Type and notices are set at intake and enrichment. A paper that is retracted later is flagged when `refetch-fulltext.py --notices` is run (see [Re-fetching](vault-pipeline/README.md#re-fetching-papers-you-already-have)).

Frontmatter is the search and navigation surface. The body is the evidence. The date a paper was added is deliberately not in the frontmatter; it lives in a sidecar (see below).

### `status:`: publication status

| Value | Meaning |
|---|---|
| `in-review` | Unpublished manuscript that [may be shared with the services used here](#unpublished-in-review-and-preprint-manuscripts). **Never cite as published evidence.** |
| `preprint` | bioRxiv or medRxiv with a DOI; may or may not have a PMID. |
| `in-press` | Accepted; may have a PMID; not final. |
| (omitted) | Standard published paper. The default. |

### `enrichment_status:`: how the paper was ingested (set automatically)

| Value | Set by | Meaning |
|---|---|---|
| `pmcid` | `add-paper.py`, `upgrade-stubs.py` | JATS full text from PubMed Central, checked to have real body sections. |
| `epmc` | `add-paper.py`, `upgrade-stubs.py` | Same tier as `pmcid`; Europe PMC surfaced the PMCID (or supplied the body) when PubMed had not linked it. |
| `biorxiv` | `add-paper.py --biorxiv` | JATS full text from bioRxiv or medRxiv. |
| `publisher-html` | `add-paper.py --html`, `extract-mhtml.py` | Open publisher full text ingested by hand, behind a quality gate. |
| `pubmed` | `enrich-paper.py`, `convert-vault.py` | PubMed metadata; full text, if any, from PDF conversion. |
| `llm` | `enrich-llm.py` | Metadata extracted by an LLM for a paper PubMed could not match. |
| `abstract-only` | `add-paper.py` | No full text yet. The nightly stub upgrade re-checks these. |
| `failed` | `enrich-paper.py` | PubMed lookup found no match. `enrich-llm.py` picks these up. A lookup that failed on a network error is not a "no match": the note is left unchanged and retried. In-press papers and papers already enriched by the LLM are never stamped `failed`. |

`fulltext_tier.py` also recognizes `user-supplied-xml` and `arxiv-preprint` (top tier) for files you add by hand; no shipped script sets them.

### The full-text ladder

`vault-pipeline/scripts/fulltext_tier.py` is the one definition, used by intake, deduplication and the upgraders. Text only moves **up**:

| Tier | Source | `enrichment_status` |
|---|---|---|
| 3 | JATS / XML | `pmcid`, `epmc`, `biorxiv`, `user-supplied-xml`, `arxiv-preprint` |
| 2 | Publisher full-text HTML or a saved `.mhtml` page (manual only, never automated) | `publisher-html` |
| 1 | PDF text from Docling | anything else with `full_text: true` |
| 0 | No body | `abstract-only`, `failed`, or `full_text` false |

- `add-paper.py --html` and `extract-mhtml.py` refuse to overwrite a body that is already tier 2 or 3.
- `upgrade-stubs.py` runs three phases each night: abstract-only stubs to JATS, PDF text to longer JATS, and publisher HTML to JATS whenever a real body appears.
- `check-duplicates.py` only keeps a copy from the highest tier present, and only moves a file whose text is already in the kept copy. An abstract never replaces full text, and a long PDF copy never evicts a cleaner HTML or JATS copy.
- Before a body is replaced, `text_compare.py` compares the two texts. If the new one lacks a section, a table or half of the old text, or if the old one holds anything that its sources do not account for (so the user may have written it), the old text stays and a `KEPT` line says why.
- `jats_text.py` is the one converter from JATS XML, used by intake and both upgraders. It keeps all body text (including an introduction outside any titled section, which gets the heading "Main text"), figure legends, tables as Markdown, boxes, lists and appendices, in document order. From the end of the paper it keeps methods, data availability, abbreviations, figures and tables, and Cochrane's study tables (a section over 10,000 words is replaced by a line that gives its title and length). The other sections there, such as acknowledgements and funding, are left out, and a last line names them. Images and the reference list are left out. A table that does not convert leaves a line that says so.
- Raised numbers never join what stands before them: a reference is written `[36]`, a power or footnote mark `^36`. Equations are written on one line with the brackets that keep their value, for example `(1/(x+1)) y`. An equation without a safe form is kept as TeX when the source has it, and otherwise leaves a line that says so.
- Europe PMC is used to *discover* PMCIDs that PubMed has not linked yet; the text itself comes from NCBI (`efetch db=pmc`), with Europe PMC's `fullTextXML` as a backup.

## The navigation layer (`$NAV_DIR`)

Three layers of pull-based navigation. The vault is the data; this is how you find things in it without reading every paper.

**Layer 1: `_index.md`.** Master lookup table, one row per paper: filename, PMID, year, first author, journal, type, topics. Read it first to confirm what is in the vault. Regenerated nightly. The footer (topic-cluster cross-reference) is sorted deterministically so the index does not churn when cluster membership shifts slightly.

**Layer 2: `_topic-*.md` files.** Themed paper lists with one-line key findings per paper and a "Related clusters" footer. Generated nightly by `cluster-vault-graph.py` with Leiden community detection on the k-NN embedding graph (k=15; `sync-vault.sh` passes resolution 8.0 and soft-membership percentile 50), then labelled by `claude -p` (Sonnet, zero tools) with a label cache (`_topic-cache.json`). A cluster is relabelled when its membership changes by more than 10%. **Cluster names are dynamic**; never hardcode them. Each header reads `Papers: N (core: X, related: Y)`: size a cluster by its core, and treat a total/core ratio of 3 or more as a diffuse cluster (the fix is a **lower** `--percentile`).

**Layer 3: individual papers.** Full text and frontmatter, retrieved with QMD's `get` or a direct file read.

### Sidecars and other artifacts

| File | Written by | Contents |
|---|---|---|
| `_related-papers.json` | `relate-papers.sh` | Scored vector neighbors per paper, computed from embeddings already in QMD (zero API calls). The canonical source for "what is near this paper". Recomputed in full on every run, so deleted papers drop out and new ones appear in older papers' lists. Refuses to overwrite when the old file has 100 or more entries and the new one would be under half of it. |
| `_added-dates.json` | `add-paper.py`, `upgrade-preprints.py`, `added-dates-backfill.py` | When and how each paper was added (`via`: `manual`, `digest-save`, ...). Entries are never overwritten; writers take a lock. Read by the digest's drift check. |
| `_organism-facet.json` | `extract-organism.py` (on demand) | Organism per paper from PubMed MeSH check-tags. No LLM calls. |
| `_last-checked.json` | `upgrade-preprints.py`, `upgrade-stubs.py` | When each paper was last checked, per script. The nightly `--batch` runs take the least recently checked papers first, so none is starved. A network failure is not recorded, so that paper is retried first. Disposable. |
| `_manifest.json` | `convert-vault.py` | Converted sources, so re-converting the same PDF is a no-op. Each entry holds the file's checksum and counts only while the content is the same: another PDF under an old name is a new document. `skip: true` blocks a source until its file changes. |
| `_pipeline-texts.txt` | every script that writes a note's text | Checksums of the texts the pipeline wrote. A note whose text is listed holds nothing of the user's and may be upgraded. |
| `_topic-bridges.md` | `cluster-vault-graph.py` | Papers that bridge two or more clusters. |
| `_topic-other.md` | `cluster-vault-graph.py` | Papers with no embedding yet. Growth here is an embedding problem, not a clustering one. |
| `paperqa-index/` | `paperqa-index.py` | PaperQA2's `.pkl` index. Tracks body-text sha256 and the PaperQA2 document key per file (`indexed-files.json`), so full-text upgrades trigger a re-index, frontmatter-only edits do not, and the text of deleted papers and older versions is removed. |
| `removed-duplicates/` | `check-duplicates.py` | Copies the duplicate check took out of the vault. Move a file back to undo. |
| `replaced-notes/` | `upgrade-stubs.py`, `upgrade-preprints.py`, `convert-vault.py`, `add-paper.py`, `extract-mhtml.py` | The version of a paper file from before its body was replaced. An earlier copy is never overwritten (`-2`, `-3`, ...). |
| `health-reports/` | vault librarian | Dated health reports (the default `REPORT_DIR`). |

## The Pipeline Contract: hard rules

Anything that writes into the vault must obey these. Past violations caused embedding-cost spikes.

1. **Paper markdown in `$VAULT_DIR` is primary content.** QMD embeds it. **Never write derived metadata into it as a recurring operation.**
2. **Derived artifacts live in `$NAV_DIR`.** Topic clusters, index files, sidecars, caches, manifests. Outside the search stack's scan path; never embedded.
3. **Any write to paper frontmatter is a deliberate re-embedding event.** It changes the file hash and triggers a QMD re-embed.
   **The body belongs to the pipeline.** The nightly run can replace the text of a paper file with a better source, so users should keep their own notes in a separate file outside `$VAULT_DIR`. A script that replaces a body must go through `replace_body()` in `safe_write.py`, which saves the old file to `$NAV_DIR/replaced-notes/` first and changes nothing if it cannot, and must ask `keeps_content()` in `text_compare.py` before that. A new note is written with `create_note()`, which lists its text as unedited.
4. **Sidecars are authoritative for volatile data.** `_related-papers.json` for neighbors, `_added-dates.json` for add dates, `_organism-facet.json` for organism. Never write these into frontmatter.
5. **QMD `--collection` does not scope `embed` or `update` in the pinned version.** For `embed` this was fixed upstream in May 2026 ([tobi/qmd#558](https://github.com/tobi/qmd/issues/558)), after the version used here. Until the pin moves, cron ordering does the scoping. **Never combine `-f` (force) with `-c` (collection)**: the `-c` is dropped and `-f` wipes vectors globally.
6. **Every QMD call that can embed goes through `qmd-openrouter.sh`.** A bare `qmd embed` uses QMD's small local model; the patched store then refuses to mix dimensions.
7. **Reviews and topic clusters are navigation aids, not evidence.** Cite primary papers, not the cluster file or the librarian's report.
8. **In-review papers are never cited as published evidence.** The `status:` field exists to flag them.

### Pre-flight checklist for any new pipeline step

1. Does it write to a file the search stack indexes?
2. Is the thing written *primary content* or *derived metadata*? Derived goes to a sidecar in `$NAV_DIR`.
3. Is the write deterministic on stable input, or does it shift run to run (LLM labels, timestamps, random seeds)? Non-deterministic writes cause churn.
4. Will anything consume it through vector search, or only by path? Path-only must not be embedded.
5. Does it filter on `status:` and skip papers owned by a sibling script?
6. If it calls an LLM, does it run with zero tools or a short allowlist, and write through a script?

## Scheduled LLM steps

Every unattended `claude -p` call reads text the owner did not write (paper bodies, titles, abstracts, log lines), so each holds as few tools as the job allows. [`docs/unattended-claude.md`](docs/unattended-claude.md) is the full guide; the rule in short:

- **Pattern Z, zero tools.** `enrich-llm.py`, `integrate-paper.sh`, cluster labelling in `cluster-vault-graph.py`, and every digest call (scoring, summaries, topic checks, drift drafts) run with `--tools ""`, an empty `--mcp-config` with `--strict-mcp-config`, and `--permission-prompts none`. Paper text is wrapped in untrusted-content markers. The model returns JSON; a script validates it and writes. In `integrate-paper.sh` the JSON reaches the frontmatter patcher through a temp file, never spliced into code.
- **Pattern R, restricted allowlist.** The unattended librarian reads and writes files but has no shell, web, subagents or MCP servers (see [The vault librarian](#the-vault-librarian)).
- `--allowedTools ""` is **not** a restriction: it only adds allow rules and leaves the default tool set in place.
- `claude_cli.py` and `resolve-claude.sh` find the binary under cron (`$CLAUDE_BIN`, then `PATH`, then the newest nvm install, then `~/.local/bin`), set `DISABLE_AUTOUPDATER=1`, and retry once if the binary disappears mid-run while another Claude Code session updates it.
- [`docs/examples/claude-p-lint.sh`](docs/examples/claude-p-lint.sh) is an example lint that fails when a new scheduled call does not declare its pattern.

## Search and synthesis stack

Two tools. Use the cheaper one first.

**[QMD](https://github.com/tobi/qmd)**: fast search.
- BM25 keyword search: about 30 ms
- Vector search: about 2 s (3072-dimension embeddings through OpenRouter)
- Callable from Claude Code as an MCP server
- The vault is one collection (default name `science`, set with `QMD_COLLECTION`); you can keep other collections in the same index
- Optional memory cap for QMD calls with `QMD_MEM_MAX` (Linux, user systemd)

**[PaperQA2](https://github.com/Future-House/paper-qa)**: synthesis with passage-level citations.
- `.pkl` index of chunked and embedded papers, updated nightly for changed bodies
- 30 to 60 s per query
- Returns an answer with quoted passages and source filenames
- Default models through OpenRouter: `openrouter/anthropic/claude-sonnet-5.5` (answers), `openrouter/anthropic/claude-haiku-4.5` (evidence summaries); override with `PQA_LLM` and `PQA_SUMMARY_LLM`
- Use it for mechanism questions, gap analyses and evidence summaries, not for "find papers about X" (use QMD)

### 4-tier paper reading protocol

Use the cheapest tier that answers the question.

| Tier | Method | When |
|---|---|---|
| 1 | Topic-cluster `key_findings` (from `_topic-*.md`) | Always first. Answers most questions. |
| 2 | QMD `get` with a line cap (about 80 lines) | Frontmatter and abstract, before any deeper retrieval. |
| 3 | `/deep-synthesis` (PaperQA2) | When the abstract is not enough. |
| 4 | A subagent reading the full paper | Papers over 30k characters that need methods, data tables or exact quotes. Never load these into the main session. |

## Intake pipeline

Three ways in: the research digest (discovery, below), `add-paper.py` by identifier, and PDFs through Docling.

### By identifier: `add-paper.py`

```bash
add-paper.py 12345678 87654321                     # PMIDs
add-paper.py 10.1234/abcd https://doi.org/10.1234/abcd https://pubmed.ncbi.nlm.nih.gov/12345678/
add-paper.py --ris papers.ris                      # RIS file
add-paper.py --file pmids.txt --batch-size 50      # bulk
add-paper.py --biorxiv 10.1101/2024.01.01.123456   # bioRxiv / medRxiv
add-paper.py --html URL [--doi DOI] [--selector CSS]   # open publisher page
add-paper.py --via digest-save 12345678            # provenance label for the date sidecar
```

Per paper: resolve DOIs and URLs to PMIDs (anything unrecognized is skipped, because `efetch` answers junk input with PMID 10), fetch PubMed metadata, find a PMCID (PubMed, then Europe PMC), fetch JATS and **check that it has real body sections**, otherwise write an abstract-only stub, and record the add date in `_added-dates.json`. Network calls retry timeouts, dropped connections, 429 and 5xx with backoff. A lookup that still fails is logged as `LOOKUP FAILED` and listed in the run summary; the paper is written abstract-only and retried by the nightly stub upgrade. The script exits 1 when any import failed. `--biorxiv` on a DOI already in the vault as an abstract-only stub upgrades it in place.

`--html` takes open publisher full text behind a quality gate (at least 1,000 words, two headings, no paywall markers, three times the existing body on an upgrade). For publishers that block scripts but render in a browser, save the page as `.mhtml` and run `extract-mhtml.py PAGE.mhtml --into NOTE.md`.

### PDFs through Docling

For paywalled papers. Drop PDFs into `$SOURCE_DIR`. The nightly `sync-vault.sh` then runs:

1. **Convert.** Docling extracts text and structure (pdftotext as fallback). A PDF of a paper that is in the vault with full text is skipped; the PDF of an abstract-only stub fills it in. A DOI on the first two pages is only a hint: the note's title or most of its authors must be there too, and its abstract must be in the PDF. Otherwise the PDF gets a note of its own and a `WARNING` line. A document that starts as a correction, retraction notice, comment, reply or supplement never matches the paper it is about, gets that as its `type`, and gets no DOI, because the one printed in it is usually that paper's. A PDF with under 200 real words (image markers do not count, repeated lines count once) gets no note and an `ERROR` line. Files with the same name in different subfolders become `name.md` and `name-2.md`.
2. **Dedup, pass 1.** `check-duplicates.py --auto-resolve` finds files that share a valid PMID, a valid DOI or a full title. It moves a file to `$NAV_DIR/removed-duplicates/` only when no detail conflicts (IDs, year, authors, title) and its text is in the copy that stays (at least 80%, with at most 50 three-word runs missing); nothing is deleted. The kept copy takes over what its header lacks: the PMID, tags, key findings and the user's own properties. Everything else is reported as `UNCERTAIN DUPLICATE` and left in place. A run that would move more than 5 files and more than 5% of the vault moves nothing and exits 1 (`--allow-many` overrides).
3. **Enrich from PubMed.** `enrich-paper.py` searches by PMID, DOI, author and page, author and keywords, title, filename, then author alone. For every match, also by DOI, the record's abstract must be in the text; when PubMed has no abstract, the title must be at the start, and a correction only matches a correction. Every non-DOI match must share an author surname with the note. A DOI that turns out to belong to another paper is taken out of the note. Unenriched is better than falsely matched.
4. **LLM fallback.** `enrich-llm.py` sends the first 60 lines of a `failed` paper to `claude -p` (Sonnet, zero tools) for title, authors, year, journal and DOI (up to 3 per night).
5. **Dedup, pass 2.** Enrichment cleans the noisy Docling title, so a title match against an existing copy can now succeed.
6. **Stub upgrade.** `upgrade-stubs.py`, the three phases above (up to 10 per night).
7. **Preprint upgrade.** `upgrade-preprints.py` checks whether a preprint has been published (up to 5).
8. **Preprint JATS retry.** Up to 5 abstract-only bioRxiv or medRxiv stubs are re-fetched with `add-paper.py --biorxiv` (bioRxiv rate-limits, so a fetch that failed at intake gets another chance).
9. **Integrate.** `integrate-paper.sh` sends each new paper to `claude -p` with zero tools and gets back JSON with `tags` and `key_findings`; the script validates the JSON and patches that paper's frontmatter (up to 20 per night). Tags already in the note are kept and the new ones added; `key_findings` belongs to the pipeline and is replaced. A note whose frontmatter is not valid YAML gets an `ERROR` line and is left alone.
10. **Re-embed.** `qmd-openrouter.sh update`, then `embed` only if `update` succeeded. Never a forced re-embed. Then two storage checks: vec0 row-count parity and per-document chunk gaps.
11. **Relate.** `relate-papers.sh` rebuilds `_related-papers.json`.
12. **Cluster and index.** `cluster-vault-graph.py full-run`, then `generate-index.py`.
13. **PaperQA2 index.** `paperqa-index.py` indexes new papers and papers whose body sha256 changed, and removes deleted papers and outdated versions. It refuses to remove more than half of an index of 100 or more papers, which is what an unmounted vault looks like.

A failed step does not stop the later ones. It writes an `ERROR: step '...' failed` line to `sync-vault.log`, and the script exits 1 at the end, so a cron wrapper or monitor can tell. `paperqa-index.py` counts as failed when any paper could not be indexed. The converter exits 1 when a file could not be converted. The upgraders, `enrich-paper.py`, `enrich-llm.py` and `integrate-paper.sh` log a problem with a single paper and still exit 0; `enrich-paper.py` does so even when PubMed could not be reached at all (it logs a `WARNING` with the number of papers it could not check).

### Unpublished, in-review and preprint manuscripts

> **First check that the text may leave your computer.** The pipeline sends it to OpenRouter and Anthropic, the same night. Never add a manuscript you are reviewing for a journal or a funder, one under embargo, or anything with patient or other confidential data. Add your own or a colleague's unpublished manuscript only if every author agrees to that and no rule or agreement forbids it. See [`docs/responsible-use.md`](docs/responsible-use.md).

The automated pipeline handles published papers. For a manuscript that passes this check:

1. Place the file in `$SOURCE_DIR/manual/` and let the nightly conversion pick it up.
2. Add a `status:` field to its frontmatter (`in-review`, `preprint` or `in-press`).
3. `integrate-paper.sh` works normally on whatever text is there.
4. When it is published: update `status:`, add the PMID, and run `enrich-paper.py --force` on the file.

## Embedding model

Currently **`google/gemini-embedding-2-preview` through OpenRouter**, 3072 dimensions. The vault, the PaperQA2 index and the research-digest profile share this vector space. **Keep them on one model**: mismatched models give nonsense neighbors.

The name format differs by tool:
- QMD wrapper (`QMD_EMBED_MODEL`): `google/gemini-embedding-2-preview`
- PaperQA2 / litellm (`PQA_EMBEDDING_MODEL`): `openrouter/google/gemini-embedding-2-preview`

`relate-papers.sh` uses `MIN_SCORE=0.83`, calibrated for this model. Re-tune with `--dry-run --min-score X` if the model changes.

`qmd-openrouter.sh embed -f` is a **global wipe**: it clears every collection's vectors and re-bills the whole index. Use it by hand, only for a deliberate model migration, with `QMD_ALLOW_VEC_RECREATE=1`.

## The vault librarian

A Claude Code agent ([`claude-code-agents/vault-librarian.md`](claude-code-agents/vault-librarian.md)) that audits pipeline health and writes a dated report to `$REPORT_DIR`: last night's sync, paper counts and integration backlog, metadata quality, cluster quality (core versus total size; HETEROGENEOUS, DIFFUSE, REDUNDANT and MISLABELED observations), QMD index integrity, cron jobs, digest run reports and a maintenance watchlist. It detects and reports; it never edits papers or scripts.

One agent file, two modes:

- **Interactive.** You ask for a health check in a Claude Code session, and the agent runs each check's shell command itself.
- **Unattended.** `run-vault-librarian.sh` (cron, Tue/Fri 4 AM) first runs `vault-health-collect.sh`, which performs every check and writes a facts file. It then runs the agent with Read, Glob, Grep, Write and Edit only (Pattern R): no shell, no web, no subagents, no MCP servers, writes confined to the report directory. It checks that a new dated report appeared, logs cost and permission denials, writes a status file to `$LIBRARIAN_STATE_DIR/cron-health/vault-librarian.json`, and exits non-zero on any failure. Point a monitor that does not depend on Claude Code at that file.

The agent reads your fix log (`$FIX_LOG`) first and tags each finding `[NEW]`, `[RE-FLAG: see fix log YYYY-MM-DD]` or `[KNOWN COSMETIC]`, so an issue you already investigated is not raised as new every run. A new check goes in both files: a section in the agent and a function in the collector.

## Research digest

A weekly discovery pipeline and web site. It polls PubMed (journal sweeps and topic searches), bioRxiv and NIH RePORTER; ranks candidates by embedding similarity to a profile built from your seed papers; scores every candidate with `claude -p` (zero tools) for relevance and surprise; summarizes those at relevance 3.0 and above; stores the results in a database (Supabase in the live deployment); and serves a site (Vercel) with curated picks, the weekly digest and grants.

**Topics as data.** Your research interests live in `research-digest/pipeline/config/topics.json` (copied from `topics.example.json`, gitignored): a researcher header, one entry per topic with a scoring-prompt line and its PubMed searches, and calibration examples. The scoring prompt and the PubMed searches are both built from this file. `topics.js` validates it fail-closed before any fetch: an active topic with searches but no prompt line stops the run, because its papers would score low and be marked seen forever. `topic-apply.js` is the only writer (`add`, `edit`, `fade`, `retire`, `reactivate`), under a lock with an atomic rename and a history entry per change. `topic-check.js` tests a draft first: weekly volume, coverage of anchor PMIDs and sample scores. The `/new-topic` skill wraps both.

**Living Interests.** `interest-drift.js` runs once a month. It reads `_added-dates.json` and the vault's `_topic-*.md` clusters, and when three or more papers you added in the last 90 days sit in one cluster that no current search would catch, it drafts a topic, checks it with `topic-check.js`, and stores it as a suggestion. It also proposes fading a topic you never save from. The digest page shows the suggestion as a card (Add / Not now / Never, or Fade / Keep / Never ask). An accepted card is applied by Step 0 of the next weekly run, before polling.

**Weekly run.** `bin/research-digest.sh` runs Step 0 (apply accepted topics), polls and scores papers, polls and scores grants (new awards only by default), and prunes run folders after `DIGEST_RETENTION_DAYS` (56). `bin/digest-qc.sh` checks a few hours later that the run landed (Healthy / Warning / Broken); `bin/interest-drift.sh` runs the drift check. Both alert through `DIGEST_ALERT_CMD` if you set it.

Reliability features:

- **Run-scoped artifacts.** Each run writes to `runs/<YYYYMMDDTHHMMSS>/`, including a snapshot of `topics.json`, so one run scores under one configuration.
- **Seen-state on success only.** PMIDs are marked seen only after the database write succeeds; an aborted run leaves dedup state untouched and the next run retries.
- **Retry queue.** Candidates whose scoring failed or came back invalid persist in `data/retry-queue.json` and are re-scored first next week.
- **Validated, fail-closed scoring.** A response must contain exactly the expected ids with scores from 1 to 10. If the batch failure rate passes `DIGEST_SCORING_ABORT_THRESHOLD_PCT` or `DIGEST_SUMMARY_ABORT_THRESHOLD_PCT` (default 50), the run aborts before any database write.
- **Tests.** `npm test` in `pipeline/` and `frontend/`, with no network, keys or database.

The librarian's section 8 audits the latest run report. Saving a paper on the digest page sets a queue flag (`synced_to_vault`); an importer that reads the flag and calls `add-paper.py --via digest-save` is yours to write. Detail: [`research-digest/pipeline/README.md`](research-digest/pipeline/README.md).

## Automation schedule

Example crontab in [`cron/example-crontab`](cron/example-crontab):

| Schedule | Job |
|---|---|
| Daily midnight | Vault pipeline, `sync-vault.sh` |
| Daily 1 AM | Optional: other-collection re-embed (after the vault sync; see Pipeline Contract item 5) |
| Monthly, 1st, 3:30 AM | Optional: date-added sidecar repair, `added-dates-backfill.py` |
| Tue/Fri 4 AM | Vault librarian, `run-vault-librarian.sh` |
| Sunday 4 AM | Research digest, `bin/research-digest.sh` |
| Sunday 9 AM | Research digest drift check, `bin/interest-drift.sh` (runs once a month) |
| Sunday 9:15 AM | Research digest QC, `bin/digest-qc.sh` |

**Critical ordering:** any other-collection re-embed must run *after* the vault re-embed. The pinned QMD ignores the `--collection` flag; ordering is the only enforcement.

## Recovery

| Failure mode | First step |
|---|---|
| Embedding-cost spike or an unexpected re-embed of many papers | A Pipeline Contract violation: find the script writing to paper frontmatter, or rewriting `$NAV_DIR` files non-deterministically. |
| `qmd update` aborts with `UNIQUE constraint failed: documents.collection, documents.path` | The document-upsert patch is missing: re-apply `store.ts.patched`. Until then new papers are not searchable. |
| QMD `SQLITE_CONSTRAINT_UNIQUE` on embed | Duplicate source files in the vault. Run `check-duplicates.py --auto-resolve` first; do **not** run `qmd cleanup` as a first resort (it destroys the embedding cache). |
| `vec_rowids` collapses to near zero while `content_vectors` stays full | The dimension-mismatch wipe. Blocked at the source by the `store.ts` patch; if you see it, the patch was lost in a QMD update. Re-apply both patches, then rebuild deliberately with `qmd-openrouter.sh embed -f`. |
| `vec_rowids` about equal to `content_vectors` but a document's chunk sequence has gaps | A partial embed (transient API errors mid-run). Plain `qmd embed` will not retry, because it keys on `seq=0`. Repair: `DELETE FROM content_vectors WHERE hash IN (affected hashes)`, then `qmd-openrouter.sh embed`. |
| `add-paper.py` reports `LOOKUP FAILED` | A network or server error, not a missing paper. The paper was written abstract-only; the nightly stub upgrade retries it, or re-run the command later. |
| bioRxiv intake failing | `api.biorxiv.org` often answers "Not available" and `www.biorxiv.org` blocks Python's TLS fingerprint; `add-paper.py` falls back to `curl`. Rate-limited preprints are retried nightly (step 8). |
| A `claude -p` step logs `FATAL` or `ERROR` under cron | The binary was not found or vanished mid-update. Set `CLAUDE_BIN`, check the resolver order in [`docs/unattended-claude.md`](docs/unattended-claude.md); the rest of the chain still ran. |
| The librarian's status file says `fail`, or no new report | Read `$LIBRARIAN_STATE_DIR/vault-librarian.log`: collector failures, permission denials and cost are logged there. |
| A pipeline step writes to papers outside its lane | Every nightly script that writes frontmatter must filter on `status:` and skip categories owned by sibling scripts. |
| Research digest run aborted or partial | Read `runs/<latest>/run-report.json`. Aborted runs leave seen-state uncommitted, so the next run re-polls; `bin/digest-qc.sh` reports the same check against the database. |

## Why this design

Each choice came from a real incident or constraint:

- **Sidecars instead of frontmatter for volatile data.** Writing neighbors into frontmatter triggered a vault-wide re-embed every time relationships were recomputed. The same reasoning put add dates and organism into sidecars.
- **Dynamic clustering instead of a static topic registry.** A hand-curated registry drifted out of sync with the papers. Leiden community detection on the embedding graph updates itself.
- **A one-way full-text ladder.** Earlier dedup and upgrade logic compared word counts, so a long but garbled PDF copy could replace clean JATS. Ranking by source first makes every replacement an improvement.
- **Checking that PMC returned real body sections.** Some PMC responses are abstract-only with full-text headers; a false `full_text: true` polluted synthesis.
- **Zero tools for scheduled LLM steps, and the model's JSON passed by file.** The model reads untrusted paper text, so it holds nothing it could misuse, and a script decides what gets written. An earlier version spliced the JSON into Python source, where a string containing three quotes could run code.
- **Reported failures, not silent ones.** A lookup that failed is reported as `LOOKUP FAILED`, not as "no full text"; `embed` runs only after a successful `update`; the librarian writes a status file another tool can watch.
- **Body-sha256 tracking in the PaperQA2 index.** Full-text upgrades change the body; frontmatter edits do not. Tracking hashes re-indexes only papers whose evidence changed.
- **Backstops at three levels for each known failure mode.** A root-cause fix in the script or patch, a nightly check at the same layer, and the Tue/Fri librarian sweep. The `QMD_ALLOW_VEC_RECREATE` guard in `store.ts`, the parity and chunk-gap checks in `sync-vault.sh`, and the librarian's section 6b cover one such failure (vector-store wipes and partial embeds); the same shape applies to dedup ordering, stuck frontmatter states and the neighbor-sidecar shrinkage guard.

## See also

- [`docs/setup.md`](docs/setup.md): step-by-step install
- [`docs/customization.md`](docs/customization.md): what to change for your research area
- [`docs/unattended-claude.md`](docs/unattended-claude.md): running `claude -p` from cron
- [`docs/lessons-learned.md`](docs/lessons-learned.md): what running this unattended taught
- [`docs/responsible-use.md`](docs/responsible-use.md): human judgment, provenance, NIH and journal policies
- [`docs/whats-not-included.md`](docs/whats-not-included.md): what you will need to build yourself
