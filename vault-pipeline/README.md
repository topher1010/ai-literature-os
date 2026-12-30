# `vault-pipeline/`

Scripts that intake, enrich, and index papers in the vault, plus the QMD patches.

```
vault-pipeline/
├── scripts/
│   ├── sync-vault.sh           # Top-level nightly orchestrator
│   ├── add-paper.py            # PMID/DOI-first intake (PMIDs, DOIs, RIS, bioRxiv, --html)
│   ├── convert-vault.py        # PDF/DOCX → markdown via Docling
│   ├── check-duplicates.py     # PMID/DOI/title dedup; keeps the best full-text copy
│   ├── enrich-paper.py         # Tier 2: PubMed metadata
│   ├── enrich-llm.py           # Tier 3: Claude Sonnet fallback (zero tools)
│   ├── upgrade-stubs.py        # Ratchet papers up the full-text ladder (PMC, Europe PMC)
│   ├── upgrade-preprints.py    # Check preprints for published versions
│   ├── integrate-paper.sh      # LLM tags + key findings (zero tools, structured output)
│   ├── generate-index.py       # Rebuild _index.md
│   ├── cluster-vault-graph.py  # Leiden community detection + LLM labels
│   ├── relate-papers.sh        # Cosine-similarity neighbor sidecar
│   ├── paperqa-index.py        # PaperQA2 index update (body-sha256 tracked)
│   ├── pqa-query.sh / .py      # PaperQA2 query wrapper
│   ├── qmd-openrouter.sh       # QMD wrapper that routes embeddings via OpenRouter
│   ├── pubmed-helper.py        # PubMed E-utilities CLI used by the skills
│   ├── refetch-fulltext.py     # Get missing text and retraction notices for papers you already have
│   ├── extract-mhtml.py        # Full text from a browser-saved .mhtml page (manual)
│   ├── extract-organism.py     # Organism facet sidecar from PubMed MeSH (on demand)
│   ├── added-dates-backfill.py # Fill gaps in the date-added sidecar
│   ├── parse-endnote.py        # Extract PMIDs from Endnote XML (one-off utility)
│   │   # shared modules, imported or sourced by the scripts above:
│   ├── fulltext_tier.py        # The full-text ladder, in one place
│   ├── jats_text.py            # The one JATS XML to Markdown converter
│   ├── note_fields.py          # Read the fields that identify a paper, without a YAML parser
│   ├── text_compare.py         # What would be lost if a paper's text were replaced
│   ├── pubmed_record.py        # The one PubMed record reader (whole abstracts, types, retractions)
│   ├── added_dates.py          # Date-added sidecar writer (never raises)
│   ├── last_checked.py         # Last-checked sidecar for the nightly upgraders (never raises)
│   ├── frontmatter_yaml.py     # The one frontmatter field writer (quoting rules)
│   ├── safe_write.py           # Replace a note or index file without leaving half of it behind
│   ├── claude_cli.py           # Resolve `claude`, run it with zero tools (Python)
│   ├── resolve-claude.sh       # Same, for shell scripts
│   └── empty-mcp.json          # Empty MCP config used by the zero-tool flags
├── qmd-patches/                # Patches against pinned QMD commit
│   ├── README.md               # Which commit + how to apply
│   ├── llm.ts.patched          # OpenRouter transport + loud-fail
│   └── store.ts.patched        # vec0 UNIQUE fix, refuse-DROP guard, document upsert
├── tests/                      # Offline regression tests: python3 -m unittest discover -s vault-pipeline/tests
└── requirements.txt            # paperqa, docling, litellm, igraph, scikit-learn, bs4, ...
```

Configuration comes from `~/.config/ai-literature-os.env` (override with `ENV_FILE`); see [`../.env.example`](../.env.example). The shell scripts load it with `set -a` so the Python scripts they start inherit every variable. To run a Python script by hand, load it the same way: `set -a; source ~/.config/ai-literature-os.env; set +a`. A bare `source` does not export plain `VAR=value` lines, and the script then exits with `VAULT_DIR not set`.

## Nightly flow (`sync-vault.sh`)

1. Convert new PDFs/DOCX from `$SOURCE_DIR`.
2. Dedup pass 1, PubMed enrichment, LLM enrichment for stragglers, then **dedup pass 2**. PDFs without a PMID arrive with a noisy Docling title; only after enrichment cleans the title can a title match against an existing canonical copy succeed.
3. `upgrade-stubs.py` (ratchet up the full-text ladder), `upgrade-preprints.py` (preprint → published), then a JATS retry for abstract-only bioRxiv/medRxiv stubs (bioRxiv rate-limits, so a JATS fetch that failed at intake gets up to 5 retries per night).
4. LLM integration (tags + key findings).
5. `qmd-openrouter.sh update`, and `embed` only if `update` succeeded; then QMD storage health checks (vec0 row parity, per-document chunk gaps).
6. Neighbor sidecar, topic clusters (`--percentile 50`), `_index.md`, PaperQA2 index.

One bad paper or one missing binary never stops the later steps. A step that fails writes an `ERROR: step '...' failed` line to `sync-vault.log`, and `sync-vault.sh` exits 1 at the end; it exits 0 only when every step succeeded.

## Full-text ladder

`fulltext_tier.py` is the single definition, used by intake, dedup and the upgraders. Text only ever moves **up**, never to a version that lacks a section, a table or half of the old text, never over [anything you wrote](#what-happens-to-text-you-wrote-in-a-note), and the old file is saved to `$NAV_DIR/replaced-notes/` before its body is replaced:

| Tier | `enrichment_status` | Source |
|---|---|---|
| 3 | `pmcid`, `epmc`, `biorxiv`, `user-supplied-xml`, `arxiv-preprint` | JATS/XML |
| 2 | `publisher-html` | Publisher full-text HTML (`add-paper.py --html`) or a saved page (`extract-mhtml.py --into`). Manual only, never automated. |
| 1 | `pubmed`, `llm`, ... with `full_text: true` | PDF / Docling text |
| 0 | `abstract-only`, `failed` | No body |

- **Europe PMC** is used for PMCID *discovery*: its link table sometimes knows a PMCID that PubMed's own record has not linked yet. The text is then fetched from NCBI (`efetch db=pmc`), with Europe PMC's `fullTextXML` as a backup. Do not query Europe PMC's `MED/<PMID>/fullTextXML`; that endpoint is keyed by PMCID and returns 404 for every PMID.
- `upgrade-stubs.py` phase 1 upgrades `abstract-only` stubs, phase 2 replaces PDF text with longer PMC JATS, phase 3 re-checks `publisher-html` papers and replaces them with JATS whenever a real body appears (no length test: clean JATS can be shorter than verbose HTML).
- `check-duplicates.py` keeps a copy from the highest tier present and moves another file to `$NAV_DIR/removed-duplicates/` only when nothing conflicts and its text is in the kept copy (at least 80%, with at most 50 three-word runs missing). So an abstract never replaces full text, and a supplement or reading notes that carry the article's DOI or PMID stay where they are. The rest is reported as `UNCERTAIN DUPLICATE`. It never deletes.

## Intake details (`add-paper.py`)

- Positional identifiers may be PMIDs, PubMed URLs, doi.org URLs or bare DOIs. DOIs are resolved to PMIDs via NCBI esearch. Anything else is skipped, because `efetch` silently answers PMID 10 for junk input.
- Network calls retry timeouts, dropped connections, 429 and 5xx (2 s, then 6 s). A lookup that still fails is logged as `LOOKUP FAILED` and listed in the run summary; the paper is written abstract-only, and the nightly `upgrade-stubs.py` re-checks it. A failed lookup is never reported as "no full text".
- `--biorxiv` on a DOI that is already in the vault as an abstract-only stub upgrades it in place instead of skipping.
- `--html URL [--doi DOI] [--selector CSS]` ingests open publisher full text as `publisher-html`, behind a quality gate (at least 1,000 words, 2 headings, no paywall markers, at least 3x the existing body on upgrade). The default selector fits Springer Nature article pages. Needs `pandoc` and `beautifulsoup4`. The page is untrusted: a DOI read from it replaces an existing note only when the same DOI is in the URL or the page title matches the note's title (otherwise pass `--doi`), notes are matched on their frontmatter `doi:` only, and meta-tag values are checked (digits-only PMID, DOI shape, four-digit year, one line) before they reach the file name or frontmatter.
- Exit code is non-zero when any import failed, so an importer calling it never records a failed import as done.
- `--via LABEL` sets the provenance recorded in the date-added sidecar (default `manual`).

For publishers that block scripted access but render in your browser, save the full-text page as `.mhtml` and run `extract-mhtml.py PAGE.mhtml --into NOTE.md` (`--dry-run` first). Check the page is the right paper before writing.

## Re-fetching papers you already have

If your vault was built before December 30, 2026, papers from PubMed Central can lack their introduction (when it has no section title), figure legends and tables, and retractions were not recorded. `refetch-fulltext.py` fetches them again:

```bash
refetch-fulltext.py --dry-run --limit 20   # see what would change
refetch-fulltext.py --limit 100            # do 100 papers; run it again to go on
refetch-fulltext.py --notices              # every paper with a PMID: retractions, concerns, corrections, types
```

- It saves the old file to `$NAV_DIR/replaced-notes/` and keeps your tags and properties.
- It leaves a note alone, and lists it as `KEPT`, if the note holds anything that PMC and PubMed do not account for; see [What happens to text you wrote in a note](#what-happens-to-text-you-wrote-in-a-note).
- A note that you change while the command runs is left alone and reported as an `ERROR`, also with `--notices`. The next run does it.
- An answer from PMC that is not an article (an error page, an empty reply) counts as "no answer", and the paper is tried again on the next run.
- If PMC says that it has no full text and only Europe PMC, the backup, is down, PMC's answer counts. The paper is done, and the summary lists it under `no full text at PMC, Europe PMC silent`. To ask again later, use `--again` with the file names.
- It asks NCBI for at most two papers per second. For more than about 100 papers, run it at night (US Eastern time) or at the weekend, as NCBI asks, and not while the nightly sync is running.
- Stop it with Ctrl-C at any time. Progress is in `$NAV_DIR/_refetch.json`, and `--again` ignores it.
- Every changed note is embedded again by the next sync, in both indexes, which is billed.
- Papers from PDFs, publisher pages and bioRxiv are covered only by `--notices`. Run that mode now and then: nothing else notices that a paper was retracted after you added it.

## What happens to text you wrote in a note

A script replaces the text of a note (re-fetching, the nightly upgrades, a PDF for an abstract, adding a paper again) only if it knows that nobody has written in it:

1. **The text is exactly as the pipeline wrote it.** Every text that a script writes is listed by checksum in `$NAV_DIR/_pipeline-texts.txt`. One added word takes the note off the list.
2. **Or the source accounts for all of it.** For a note that is not on the list, every line must be in the article's XML, the PubMed abstract or the PDF that would replace it. This covers notes from before the list existed.

Otherwise the text stays as it is, and the log says `KEPT the text of ...`, quotes the first place it could not account for, and lists all such notes at the end of the run (`Left alone, ...`). This holds for a sentence, a single word, a changed number, a `[[link]]`, a callout, a task, a tag or a highlight. The same happens when the new version would lack a section, a table or half of the old text.

What it does not do:

- Text you **deleted** from a note comes back with the next version.
- A remark that is word for word a line of the paper counts as the paper's.
- PDF, publisher-page and preprint notes from before the list existed cannot be checked, because their source is not fetched again. They are left alone. If you never write in your notes, say so once with `refetch-fulltext.py --unedited`; for single notes, give the files. It changes no note, and the old file is still saved before any later replacement.
- The header is not covered. See [Step 6 of the setup](../docs/setup.md#step-6-real-vault) for what happens to properties.

`refetch-fulltext.py` and its `--notices` mode add the older notes that they find unedited to the list.

## Sidecars in `$NAV_DIR`

Derived data never goes into paper frontmatter: any frontmatter write changes the file hash and makes QMD re-embed the paper on the next sync. `$NAV_DIR` is outside `$VAULT_DIR` and is not indexed.

| File | Written by | Contents |
|---|---|---|
| `_related-papers.json` | `relate-papers.sh` | Scored vector neighbors per paper, recomputed in full on every run. Refuses to overwrite when the old file has 100 or more entries and the new one would be under half of it (a broken vector store looks exactly like that). |
| `_topic-*.md`, `_topic-cache.json` | `cluster-vault-graph.py` | Topic clusters (`Papers: N (core: X, related: Y)`; size a cluster by core) and the label cache. |
| `_index.md` | `generate-index.py` | One-row-per-paper index. |
| `_manifest.json` | `convert-vault.py` | Converted sources, with the checksum of each file. `skip: true` blocks a source for as long as the file is the same. |
| `_pipeline-texts.txt` | every script that writes a note's text | Checksums of the texts the pipeline wrote. Without it, fewer notes are upgraded; none is at risk. |
| `_added-dates.json` | `add-paper.py`, `upgrade-preprints.py`, `added-dates-backfill.py` | `{pmid or "doi:<doi>": {pmid, doi, file, added, via, basis}}`. Never overwritten; writers lock `_added-dates.json.lock`. Keep `.lock` and `.tmp.*` out of git. |
| `_organism-facet.json` | `extract-organism.py` (on demand) | Organism per paper (`human`, `mouse`, `rat`, ...; multi-valued) from raw PubMed MeSH check-tags, keyword fallback for unindexed papers. No LLM calls. |
| `_last-checked.json` | `upgrade-preprints.py`, `upgrade-stubs.py` (`last_checked.py`) | `{scope: {file name: UTC time}}`, scope `upgrade-preprints` or `upgrade-stubs`. Each `--batch N` run takes the N least recently checked candidates (never checked first), so every paper is eventually checked. A check is recorded whether or not it found anything, but not when it failed on a network error (that paper comes first next run) and never under `--dry-run`. Missing or corrupt reads as empty with one log line; the next record replaces a corrupt file and keeps it as `.corrupt`. Writers lock `_last-checked.json.lock`. Disposable: deleting it only resets the rotation. |

## Unattended `claude -p`

Nightly LLM steps read untrusted text (paper bodies, titles) and only need JSON back, so they run with **zero tools**:

```
--tools "" --mcp-config empty-mcp.json --strict-mcp-config --permission-prompts none
```

`--allowedTools ""` is not a restriction: it only adds allow rules, so the empty form leaves the session with its full default tool set. `--tools ""` removes the built-in tools; MCP servers stay loaded unless you also pass an empty `--mcp-config` with `--strict-mcp-config`. Prompts also wrap the paper text in unguessable `EXTERNAL_UNTRUSTED_CONTENT` markers. In `integrate-paper.sh` the model's JSON reaches the frontmatter patcher through a temp file; splicing it into Python source (an earlier version did) lets a JSON string containing three quotes run code.

`claude_cli.py` / `resolve-claude.sh` also find the binary under cron (`$CLAUDE_BIN`, `PATH`, newest nvm install, `~/.local/bin`), export `DISABLE_AUTOUPDATER=1`, and retry once if the binary disappears mid-run (another Claude Code session updating the shared npm install). These flags need a recent Claude Code CLI; check `claude --help`.

## Tuning notes

- **`--percentile` lower tightens.** Soft membership puts a paper in a community when it beats the (100 − p)th percentile of that community's own members. Default 50. If total/core ratios in the `_topic-*.md` headers run above about 3, lower it; at 40 and below the related lists nearly vanish. `--resolution` and `--k` change the hard partition and do not fix diffuse related lists.
- **QMD:** always through `qmd-openrouter.sh`; `update && embed`; never a forced re-embed from cron. See [`../cron/README.md`](../cron/README.md).
- **`enrich-paper.py`** skips preprints, in-review manuscripts, and papers that are already integrated (tags + key findings) yet have no PMID: those are records PubMed does not index, and retrying them re-stamped `failed` every night. In-press papers keep retrying, since they gain a PMID on publication. Non-DOI matches also require an author surname overlap with the note.
- **PaperQA2 cost line:** register both the `openrouter/...` slug and the `anthropic/...` name litellm normalizes it to, or the printed cost reads `$0.0000`.

## How sanitization was done

All shipped scripts read paths from env vars (`$VAULT_DIR`, `$NAV_DIR`, `$SOURCE_DIR`, `$LOG_DIR`, `$PQA_INDEX_DIR`, `$CLAUDE_BIN`, `$ADDED_DATES_FILE`) and have no hardcoded `~/Projects/…` paths, lab-specific filters, or original Supabase project IDs. The pre-commit hook in `.githooks/pre-commit` enforces this on every commit.

If you fork the repo and add scripts of your own, run `git config core.hooksPath .githooks` once so the hook checks your additions too.
