# ai-literature-os

**How I built a Science Vault: a personal library of papers that an AI can read, search, and think with.**

There are three things happening in this repo:

1. **The Science Vault.** A library of papers, stored as plain markdown, in a form an LLM can use.
2. **The intake pipeline.** How papers get into the vault with their full text. New papers are discovered by a weekly research digest, added by PMID or DOI with the `/add-papers` skill during an interactive session (Claude Code, Codex, etc), or converted from PDFs with Docling from a File Dump.
3. **Grounded thinking.** LLM agents that help you search, synthesize, and brainstorm from your own vault, data, and ideas, instead of from their training data.

## An intro note from Chris

This project represents an ongoing effort to take advantage of a core strength of LLMs; to read, summarize, and interact with a large amount of text.  In addition, more recent models and harnesses (Claude Code & OpenClaw for me) have opened the door for automated, agentic, multi-step tooling. In thinking about how I can best take advantage of these capabilities, engaging with the scientific literature was an obvious choice.

The project began with two separate goals: 1) To develop an automated approach for monitoring new publications and preprints. The vision was for the LLM to read 300 abstracts a week, and find the 10 that were most interesting to me. This led to the concept of the research-digest website.  2) To develop a method in which an LLM can assist me in reading, summarizing, and brainstorming over a large literature. The vision was for a system in which the LLM could brainstorm research ideas and gaps with me, but do so in a way that is based on a curated set of publications, not just its training data. I wanted the LLM to know my literature, so I started with my  Endnote library of  ~1000 papers, but it has continued to grow from there. Focusing on this goal led to the science vault.  More recently, I realized these two goals were connected, and now new publications identified via the research-digest can be directly embedded into the science vault for summarization and brainstorming.

I want to acknowledge up front that, except for this section, almost every word in this repo (text or code) was written by an LLM. While I cannot code, I knew what I wanted and iterated until I got something that worked.  I have primarily used Claude Code, with Codex serving as an additional reviewer/perspective. More recently I am using a OpenClaw agent.  It continues to be a work in progress, and I have some additional feature ideas, as well as occasional bugs to squash. Yet I thought it might be at a point where others might find some value. If I can vibe code it, so can you.

Finally, this isn't a turn key system or something I am actively supporting. It does not mirror my own system exactly. Instead, this is designed to provide examples of what I have done, so that others can build it for themselves. I will periodically update this repo if I add something or catch a major problem in my own workflow.  I am sure there are still bugs and new directions I could take. I am open to ideas and suggestions, so send me an email:
contact@tophertech.org

## Overview

The repo wires existing tools into one system: [QMD](https://github.com/tobi/qmd) for keyword and vector search, [PaperQA2](https://github.com/Future-House/paper-qa) for synthesis with passage-level citations, [Docling](https://github.com/DS4SD/docling) for PDF conversion, [OpenRouter](https://openrouter.ai/) for embeddings, and [Claude Code](https://docs.claude.com/en/docs/claude-code) as the agent that runs the skills and the scheduled jobs. None of the pieces is new. The repo shows how they fit together, and what it took to keep them running unattended.

It is a reference implementation, shared so you can read it, fork it and adapt it. It is not a maintained product. The system finds and synthesizes evidence; the writing is yours.

<img src="docs/img/overview.svg" alt="Overview diagram in three bands. Intake pipeline: papers come in through PDF conversion with Docling and the /add-papers skill (by PMID or DOI, during an interactive session), both feeding nightly processing (enrich from PubMed and PMC, LLM tags and key findings, vectors through OpenRouter, topic maps and paper neighbors). A third card, the weekly research digest, finds and scores new papers; its dashed arrow notes that the importer for papers saved there is not included. Science Vault: one markdown file per paper, with a navigation layer built from the papers (topic maps, paper neighbors, sidecars, the PaperQA2 index). Grounded thinking: agents search (QMD keyword and vector search), synthesize (PaperQA2 with passage citations), critique a draft's claims and brainstorm from your own papers, and a vault librarian checks the pipeline's health twice a week. A separate agent (OpenClaw, not included) reads each report and alerts you to problems." width="100%">

### 1. The Science Vault

- One markdown file per paper in `$VAULT_DIR`, with YAML frontmatter (title, authors, PMID, DOI, tags, key findings, publication status, full-text source) and the paper's text as the body. They are plain files on the machine that runs the pipeline, so any tool that reads text can use them.
- Derived data lives in a separate `$NAV_DIR` that the search index never sees: a one-row-per-paper index, topic clusters from Leiden community detection, a nearest-neighbor sidecar and a date-added sidecar. Derived data written into paper files would change their hashes and trigger paid re-embedding.
- Full text only moves up a ladder: abstract only, then PDF text, then publisher HTML, then JATS XML from PubMed Central, Europe PMC or bioRxiv. Nightly jobs look for a better source; nothing replaces a better body with a worse one.
- QMD indexes the vault for keyword search (about 30 ms) and vector search (about 2 s). PaperQA2 keeps its own index for synthesis.

### 2. The intake pipeline

Papers come in three ways:

- **The weekly research digest** ([`research-digest/`](research-digest/)) is for discovery. It polls PubMed, bioRxiv and NIH RePORTER, scores every candidate with Claude against your research interests, and shows the week on a small web site (Supabase and Vercel). Your interests are a data file, `topics.json`. A monthly check, "Living Interests", compares what you add to the vault with those topics and proposes new ones on the page. Saving a paper on the page marks it for the vault (importer not included). The live deployment is at [research-digest.tophertech.org](https://research-digest.tophertech.org/).
- **`/add-papers`** (`add-paper.py`) takes PMIDs, DOIs, PubMed or doi.org URLs, bioRxiv and medRxiv DOIs, an open publisher page (`--html`), or a page saved from your browser (`extract-mhtml.py`).
- **PDFs** dropped into `$SOURCE_DIR` are converted with Docling, matched to PubMed and deduplicated.

Every night `sync-vault.sh` enriches metadata, upgrades full text, extracts tags and key findings, re-embeds what changed, and rebuilds the clusters and indexes. The LLM steps run `claude -p` with zero tools: paper text is untrusted input, and the model only returns JSON that a script checks and writes.

### 3. Grounded thinking

Claude Code skills and an agent that work from your vault instead of from training data:

- `/science-search` finds papers in the vault and on PubMed in seconds.
- `/deep-synthesis` answers mechanism and evidence questions with PaperQA2, citing passages (30 to 60 s).
- `/critique` stress-tests a draft: it checks every PMID against PubMed and flags retracted sources and eight other failure modes.
- `/consensus-check` (optional, needs a Consensus.app account) checks one claim against a large outside index of papers.
- `/add-papers` and `/new-topic` cover the intake side.
- The vault librarian audits pipeline health twice a week.
- A scientific identity template tells the agent who it is working with.

Agents read the cheapest source that answers the question: topic-cluster key findings first, then a paper's frontmatter and abstract, then PaperQA2, and a subagent for a full paper. The operations are agent-agnostic; Codex, Cursor or a custom agent could run them against the same vault.

## What's in the box

A detailed diagram and the pipeline's hard rules are in [`ARCHITECTURE.md`](ARCHITECTURE.md).

| Component | What it does | Public maturity |
|---|---|---|
| **[`vault-pipeline/`](vault-pipeline/)** | Intake, enrichment, the full-text ladder, LLM tagging, embedding, clustering and the `$NAV_DIR` sidecars. Includes the QMD patches that route embeddings through OpenRouter and protect the vector store. | Most reusable. Adapt by changing paths and env vars. |
| **[`research-digest/`](research-digest/)** | Weekly PubMed, bioRxiv and NIH RePORTER polling, Claude scoring against `topics.json`, Living Interests, weekly QC, a retry queue, and a web front end (curated picks, weekly digest, grants). Tests run without network or keys. | Usable reference implementation. The live deployment uses Vercel and Supabase. |
| **[`claude-code-skills/`](claude-code-skills/)** | Six skills: `/science-search`, `/deep-synthesis`, `/add-papers`, `/critique`, `/new-topic` and the optional `/consensus-check`. PubMed access goes through `pubmed-helper.py`, not an MCP server. | Drop-in if you use Claude Code; `/consensus-check` needs a Consensus.app account. Otherwise a worked example. |
| **[`claude-code-agents/`](claude-code-agents/)** | The vault librarian in two modes: interactive (with a shell) and unattended (no shell, reading a facts file written by `vault-health-collect.sh`), run by a cron wrapper that writes a status file. | Template for a scheduled health agent in any system. |
| **[`templates/`](templates/)** | `scientific-identity-template.md`: fill it in and load it at the start of a science session. | Works with any agent. |
| **[`cron/`](cron/)** | Example crontab for every schedule. | Copy what you want. |
| **[`docs/`](docs/)** | [Setup](docs/setup.md), [customization](docs/customization.md), [running `claude -p` unattended](docs/unattended-claude.md) (with an example lint, [`docs/examples/claude-p-lint.sh`](docs/examples/claude-p-lint.sh)), [lessons learned](docs/lessons-learned.md), [responsible use](docs/responsible-use.md), and [what's not included](docs/whats-not-included.md). | Read before you run anything. |

## Lessons learned

[`docs/lessons-learned.md`](docs/lessons-learned.md) is the personal part of the repo. Chris kept a log of everything that broke while this system ran unattended; the page is what that log taught, from failures that make no noise to fixes that were not fixes.

The code was ported from a private system that runs unattended. The public history starts with v0.2.0 in May 2026, and most later work arrived in one large port on 2026-12-05, so the commit dates do not show how long the code has been in use.

## Run the tests

No keys, network, database or packages to install. The digest needs Node 24; the vault pipeline needs Python 3.11 or later on Linux.

```bash
(cd research-digest/pipeline && npm test)              # 155 tests
(cd research-digest/frontend && npm test)              # 95 tests
python3 -m unittest discover -s vault-pipeline/tests   # 111 tests
```

The Python tests run the real scripts on a made-up vault in a temporary folder. They cover text conversion, PubMed records, imports, PDF matching, dry runs, the duplicate check, safe writes and saved copies, failure reporting and the PaperQA2 index, not the whole pipeline. Without PyYAML, numpy or beautifulsoup4, the tests that need them are skipped and say so.

On a fresh clone the pipeline tests warn that `topics.json` and the prompt files are missing and use the shipped examples. That is expected.

## What's NOT in the box

This is tooling, not content or judgment. The repo leaves out:

- Vault content (papers, PDFs, summaries)
- The PaperQA2 index (hundreds of MB; build your own)
- A research profile embedding and a `topics.json` (build them from your own papers and interests)
- The importer that moves papers saved on the digest page into the vault
- A scientific identity (your lab, grants and collaborators)
- API keys, project IDs, deployments
- Scientific interpretation, taste, hypothesis generation, grant strategy and final claims. Those stay with the scientist.

See [`docs/whats-not-included.md`](docs/whats-not-included.md) for the full list and the reasons.

## Quickstart

There is no one-command install. You need Claude Code, [Bun](https://bun.sh), Python 3.11 or later, an OpenRouter account, and `pandoc`, `pdftotext` and `curl`. The digest also needs Node, a Supabase project and a Vercel deploy.

1. **Read [`ARCHITECTURE.md`](ARCHITECTURE.md).** The Pipeline Contract lists hard rules; breaking them costs money in re-embedding.
2. **Read [`docs/responsible-use.md`](docs/responsible-use.md).** NIH and most journals have policies on AI use in grants and manuscripts.
3. **Follow [`docs/setup.md`](docs/setup.md)**: install QMD at the pinned commit and apply the patches, install Docling and PaperQA2 in a venv, copy `.env.example` to `~/.config/ai-literature-os.env`, and run a first sync against a test vault of three PMIDs.
4. **Customize** per [`docs/customization.md`](docs/customization.md): digest topics, journal sweeps, NIH filters, seed papers, scientific identity.
5. **Schedule the jobs** from [`cron/example-crontab`](cron/example-crontab), after reading [`docs/unattended-claude.md`](docs/unattended-claude.md).

The first useful result is a small vault you can search with `/science-search` and question with `/deep-synthesis`. The digest takes longer because it needs a database and a web host.

## QMD patches

Two patched files for [QMD](https://github.com/tobi/qmd), each fixing a real failure rather than adding a feature. They live in [`vault-pipeline/qmd-patches/`](vault-pipeline/qmd-patches/) and apply to a pinned upstream commit:

- **OpenRouter transport that fails loudly** (`llm.ts`): embeddings go through the OpenAI-compatible API, and an outage stops the run instead of falling back to a local model whose vectors do not match.
- **Narrow vec0 UNIQUE handling** (`store.ts`): an over-broad catch hid dimension-mismatch and marshaling errors. Tracked upstream as [tobi/qmd#558](https://github.com/tobi/qmd/issues/558).
- **Refuse to drop the vector table on a dimension mismatch** (`store.ts`): a model migration needs an explicit `QMD_ALLOW_VEC_RECREATE=1`.
- **Document upsert** (`store.ts`): a file deleted and re-created at the same path no longer aborts `qmd update` on a UNIQUE constraint.

After any `bun update -g qmd` or QMD source pull, re-apply both files. Without them QMD falls back to its silent behaviour, which is worse than failing.

## Adapting it to your research area

Most adaptation happens in gitignored files, so a fork does not publish your choices by accident:

- **Digest topics**: copy `research-digest/pipeline/config/topics.example.json` to `topics.json` and replace the example with who you are, one topic per research interest (a scoring-prompt line and its PubMed searches), and calibration examples. The paper-scoring prompt is built from this file. After the first edit, change topics with `/new-topic` or `topic-check.js` and `topic-apply.js`.
- **Digest configs**: copy `journals-config.example.json` and `grants-config.example.json` to `*.json` and edit the journal sweeps, keyword tiers and NIH filters.
- **Digest prompts**: copy `research-digest/pipeline/prompts/*.example.txt` to `*.txt` and tune the summary and grant prompts.
- **Seed papers**: copy `research-digest/pipeline/data/seed-pmids.example.json` to `seed-pmids.json`, fill in your representative papers, and run `build-profile.js` once.
- **Scientific identity**: copy `templates/scientific-identity-template.md` to `scientific-identity.md`, fill it in, and load it at the start of a science session.

See [`docs/customization.md`](docs/customization.md) for the full walkthrough and a checklist.

## Other things built on the same setup

The same machine, agents and habits run a few other tools that are not in this repo and may be written up separately if there is interest:

- A thought-capture inbox: a quick note is researched by an agent and filed for later triage.
- A negotiation loop in which two different coding agents settle a spec over a fixed number of rounds, one writing and one reviewing.
- A daily check of installed software versions that opens a task only when an update matters.
- Personal assistant agents for reminders and email.

## Citation

If this work informs a paper, talk, or course, please cite via [`CITATION.cff`](CITATION.cff) — GitHub renders a "Cite this repository" widget in the sidebar. A methods paper describing the system is in preparation; the citation will be updated to point at it once published.

## Author

**Chris Morrison** — Research scientist (nutritional neuroscience) and executive at Pennington Biomedical Research Center.

- https://www.tophertech.org
- https://www.linkedin.com/in/christopher-morrison-4b3315369/

## License

[MIT](LICENSE). The pipeline depends on QMD (MIT) and PaperQA2 (Apache-2.0) — both compatible.
