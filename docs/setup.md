# Setup

End-to-end installation guide. Setup time depends on your prior experience with Bun, Python venvs, and OpenRouter; the initial embedding pass is proportional to vault size (see [What it costs](#what-it-costs)).

> **Prereq check.** This guide assumes Linux, a working terminal, basic command-line comfort, and that you can install system packages on your machine. If any of those isn't true, this is not the right repo for you.
>
> **macOS is not tested.** The nightly script and the librarian use options of the GNU tools (such as `xargs -d`) that macOS's own versions lack. Some steps would be skipped, and not all of them would say so. The `brew` commands below only install the packages.

## What you need

| Tool | Why | Install |
|---|---|---|
| Python ≥3.11 | Pipeline scripts + Docling + PaperQA2 | `apt install python3 python3-venv` / `brew install python` |
| [Bun](https://bun.sh) | Runtime for QMD | `curl -fsSL https://bun.sh/install \| bash` |
| `pdftotext` | PDF fallback parser | `apt install poppler-utils` / `brew install poppler` |
| `pandoc` | DOCX conversion and publisher-HTML intake (`add-paper.py --html`) | `apt install pandoc` / `brew install pandoc` |
| `curl` | bioRxiv and publisher-page fetches | preinstalled on most systems |
| `sqlite3` | Librarian storage checks | `apt install sqlite3` / `brew install sqlite` |
| [Claude Code CLI](https://docs.claude.com/en/docs/claude-code) | Tags and key findings, cluster labels, digest scoring, skills, librarian | follow Anthropic's install guide; use a recent version (the scheduled steps rely on `--tools`, `--strict-mcp-config` and `--permission-prompts`) |
| [OpenRouter](https://openrouter.ai) account | Embeddings (3072-dim Gemini) and PaperQA2 synthesis; about $10 of credit gets you started | sign up and create an API key |
| Claude Code subscription login or an Anthropic API key | Every `claude -p` step | log in once with `claude`, or set `ANTHROPIC_API_KEY` |

### Disk and memory

QMD downloads local models the first time it needs them, also when embeddings go through OpenRouter:

| When | Model | Size |
|---|---|---|
| First `embed` | embeddinggemma-300M (QMD uses it to split text into chunks) | 334 MB |
| First `vsearch` or `vector_search` | query expansion, 1.7B | 1,282 MB |
| First `query` or `deep_search` | reranker, 0.6B | 639 MB |

So the first vector search starts with a 1.3 GB download. Keyword search needs none of them. The model runs in memory: on the author's vault of about 1,500 papers, vector search peaks around 6.4 GB. `QMD_MEM_MAX` in the env file sets a ceiling.

### What it costs

Estimates from OpenRouter's list prices on 2026-12-30 and the size of 134 real open-access papers after conversion (51,000 characters on average, about 13,000 tokens). Not measured on a bill.

| Step | Estimate |
|---|---|
| Embedding, both indexes (QMD and PaperQA2) | about $0.60 per 100 full-text papers, once. A changed note is embedded again, so tagging adds about half of that. Abstract-only papers cost almost nothing |
| Tagging with Claude (`integrate-paper.sh`) | about $3 to $5 per 100 full-text papers at API prices, or usage on a Claude subscription |
| `/deep-synthesis` | several model calls per question; `pqa-query.sh` prints its own estimate after each answer |
| Research digest | not estimated. Watch the first weeks before you leave it on a schedule |

Tagging handles 20 papers a night by default, so 1,000 papers take 50 nights. Run `integrate-paper.sh --batch 200` by hand to go faster. Set a spending limit on the OpenRouter key.

Optional, for the research digest:

- Node (the frontend pins `24.x`) and `flock` (util-linux)
- [Supabase](https://supabase.com) free-tier project for paper storage
- [Vercel](https://vercel.com) free-tier deploy for the frontend

## Step 1: Clone and inspect

```bash
# Pick a stable location. Subsequent steps refer to this path as $REPO.
git clone https://github.com/topher1010/ai-literature-os.git ~/Projects/ai-literature-os
cd ~/Projects/ai-literature-os
export REPO="$PWD"
```

Read [`ARCHITECTURE.md`](../ARCHITECTURE.md). Don't skip — the Pipeline Contract has hard invariants.

> **Path convention.** The remaining steps use `$REPO` for the clone location. If your clone lives somewhere else, set `REPO` accordingly and the rest of the guide works unchanged.

## Step 2: Configure environment

```bash
cp .env.example ~/.config/ai-literature-os.env
$EDITOR ~/.config/ai-literature-os.env
```

Fill in at minimum:

```
VAULT_DIR=$HOME/literature-os/vault
SOURCE_DIR=$HOME/literature-os/sources
NAV_DIR=$HOME/literature-os/nav
OPENROUTER_API_KEY=sk-or-v1-...
```

QMD embeddings and PaperQA2 go through OpenRouter with `OPENROUTER_API_KEY`. Optionally set `OPENROUTER_API_KEY_PAPERQA` to bill PaperQA2 synthesis against a dedicated key. Every `claude -p` step (nightly tagging, cluster labels, the librarian, digest scoring) uses the Claude CLI's own login; set `ANTHROPIC_API_KEY` only if you use an API key instead. Every other variable in `.env.example` is optional and lists its default.

Then create the directories:

```bash
mkdir -p ~/literature-os/{vault,sources,nav,sources/manual}
```

## Step 3: Install QMD with the patches

QMD must be pinned to a specific commit and patched. See [`vault-pipeline/qmd-patches/README.md`](../vault-pipeline/qmd-patches/README.md) for the rationale; the commands below summarize.

```bash
# Clone QMD at the tested commit
git clone https://github.com/tobi/qmd.git ~/code/qmd
cd ~/code/qmd
git checkout 96634da

# Apply the patches
cp $REPO/vault-pipeline/qmd-patches/llm.ts.patched src/llm.ts
cp $REPO/vault-pipeline/qmd-patches/store.ts.patched src/store.ts

# Build / install via Bun (per QMD's own README)
bun install
bun link  # makes `qmd` available on PATH
```

Verify:

```bash
qmd --version
```

## Step 4: Create the Python venv and install dependencies

```bash
python3 -m venv ~/.venvs/ai-literature-os
source ~/.venvs/ai-literature-os/bin/activate
pip install -r $REPO/vault-pipeline/requirements.txt
```

The shell scripts load the env file themselves with `set -a`, which exports every `VAR=value` line to the Python scripts they start. To run scripts by hand, and for the skills (which call `add-paper.py`, `pubmed-helper.py`, `pqa-query.sh` and `qmd-openrouter.sh` by name), add these two lines to `~/.bashrc` or `~/.zshrc`. They put the venv and the scripts on your `PATH` (adjust the clone path if yours differs) and load the env file the same way:

```bash
export PATH="$HOME/.venvs/ai-literature-os/bin:$HOME/Projects/ai-literature-os/vault-pipeline/scripts:$PATH"
set -a; source ~/.config/ai-literature-os.env; set +a
```

A bare `source` is not enough: it sets the variables without exporting them, and a Python script then exits with `VAULT_DIR not set`.

## Step 5: Tiny demo path (verify the install)

Add 3 well-cited open-access PMIDs to a test vault. This exercises the full intake → enrichment → embedding → search loop end-to-end at low cost. It is the right way to validate the install before pointing it at your real corpus.

```bash
set -a; source ~/.config/ai-literature-os.env; set +a   # if not already loaded
cd $REPO/vault-pipeline/scripts

# Three open-access papers on one theme (substitute your own if you want):
# AlphaFold (Nature 2021), the AlphaFold database (NAR 2022) and AlphaFold 3
# (Nature 2024). All three should report "[pmcid]", which means PMC full text.
./add-paper.py 34265844 34791371 38718835

# Register the vault with QMD once, under the collection name the pipeline
# expects (QMD_COLLECTION, default "science").
./qmd-openrouter.sh collection add "$VAULT_DIR" --name science --mask "*.md"

# Then run the integration + index pipeline
./integrate-paper.sh --batch 3
./qmd-openrouter.sh update && ./qmd-openrouter.sh embed --collection science
./relate-papers.sh
./cluster-vault-graph.py full-run --resolution 4.0
./generate-index.py

# Build the PaperQA2 index that /deep-synthesis and pqa-query.sh read
./paperqa-index.py
```

Verify success:

```bash
ls "$VAULT_DIR"      # should show 3 .md files
ls "$NAV_DIR"        # should show _index.md, _topic-*.md, _related-papers.json

# Search with QMD
./qmd-openrouter.sh vsearch "protein structure prediction" -c science

# Ask a question with PaperQA2 (30 to 60 seconds; calls paid models)
./pqa-query.sh "How does AlphaFold 3 differ from the original AlphaFold?"
```

If all of these produced output, the install works. Two things look wrong with three papers and are not:

- **Search scores near 0.** Keyword scores measure how rare a word is, and here every paper contains "protein" and "structure". Look at whether the papers are listed, not at the scores. `/science-search` normally ignores results under 0.5; it lowers that for a small vault.
- **Clusters make no sense.** Three papers are too few.

## Step 6: Real vault

> **Keep your own notes outside `VAULT_DIR`.** The nightly run treats every Markdown file there that has a property header as a paper: it adds tags and other properties, can replace a short title, and sends the text to the model services. It can also replace the text of a paper file, for example when full text appears for a paper that had only an abstract. If you wrote anything in that text, the note is left alone instead (`KEPT` in the log), so it does not get the better version either. The previous version is always saved to `$NAV_DIR/replaced-notes/` first. [What happens to text you wrote in a note](../vault-pipeline/README.md#what-happens-to-text-you-wrote-in-a-note) has the details and the exceptions. In the properties at the top, your own tags are kept, but `key_findings` is rewritten when a paper is tagged; if it held anything that is not from the paper's own text, the note is first saved to the same folder. Enrichment and upgrades also drop comments and empty properties from that header, and join text that runs over several lines into one line.

Three intake paths. Pick whichever fits how you already work:

### A: PMID list (RIS or text file)

```bash
# From a RIS file of any reference manager (looked up by PMID or DOI)
./add-paper.py --ris library.ris

# From an Endnote XML export, extract PMIDs and DOIs (writes /tmp/endnote_pmids.txt by default)
./parse-endnote.py /path/to/library.xml

# Then ingest the new PMIDs
./add-paper.py --file /tmp/endnote_pmids.txt --batch-size 50
```

### B: Direct intake by PMID, DOI or URL

```bash
./add-paper.py 12345678 10.1234/abcd https://pubmed.ncbi.nlm.nih.gov/87654321/
./add-paper.py --biorxiv 10.1101/2024.01.01.123456
```

The run ends with a summary, and the exit code is 1 if any import failed or if anything you asked for was not found (`NOT ADDED` in the output lists it). A number in a RIS or Endnote file is used as a PMID only if PubMed's title for it matches. Preprints that PubMed does not list need `--biorxiv`. A paper marked `LOOKUP FAILED` hit a network or server error during the full-text lookup: it was written abstract-only, and the nightly stub upgrade retries it. See [`vault-pipeline/README.md`](../vault-pipeline/README.md) for `--html` (open publisher pages) and `extract-mhtml.py` (pages saved from a browser).

### C: PDF source folder

Drop PDFs into `$SOURCE_DIR/`. Then run:

```bash
./sync-vault.sh
```

**Duplicates.** The sync moves a file out of the vault only when it is clearly redundant: it shares a PMID, a DOI or the full title with another file, no detail conflicts, and its text is in the copy that stays (at least 80% of it, with no more than about 50 words missing). An abstract next to its full text is the usual case, and the full text always stays. The file goes to `$NAV_DIR/removed-duplicates/`. Nothing is deleted: move it back into the vault to undo. Before you empty the folder, look through the files for notes, tags or properties you added yourself; a few added words are not enough to stop a move, and they are not copied to the file that stays.

Everything else is left alone and written to `sync-vault.log` as an `UNCERTAIN DUPLICATE` line for you to decide: a supplement with the article's DOI, your own notes with a paper's PMID, a preprint and its published version, or a PDF next to a PubMed Central copy (the PDF has references the other lacks). If you settle one by hand, move the file you do not want out of the vault.

If a run would move more than 5 files and more than 5% of the vault, it moves nothing and reports an error. This can happen on a first import with many real duplicates. Check the list with `./check-duplicates.py --auto-resolve --dry-run`, then run `./check-duplicates.py --auto-resolve --allow-many` once. Keep `NAV_DIR` outside `VAULT_DIR`.

The first run on a real vault will be slow (proportional to paper count + your network bandwidth for PMC fetches and embedding API calls). Subsequent runs are incremental.

## Step 7: Wire up cron

Read [`docs/unattended-claude.md`](unattended-claude.md) first. It explains why the scheduled `claude -p` steps run with zero tools or a short allowlist, and how to check what a session actually holds on your Claude Code version.

Then copy what you want from [`cron/example-crontab`](../cron/example-crontab) into your crontab, replacing `$REPO` with your clone path. The nightly sync:

```cron
0 0 * * * $REPO/vault-pipeline/scripts/sync-vault.sh >> $HOME/.cache/sync-vault-cron.log 2>&1
```

**Critical:** if you have other QMD collections, they must re-embed *after* the vault sync (Pipeline Contract item 5 in [`ARCHITECTURE.md`](../ARCHITECTURE.md)).

## Step 8: Optional: Claude Code skills and the librarian agent

If you use [Claude Code](https://docs.claude.com/en/docs/claude-code), the six skills give you `/science-search`, `/deep-synthesis`, `/add-papers`, `/critique`, `/new-topic` (needs the research digest) and the optional `/consensus-check`. The vault-librarian agent adds a Tue/Fri health check. Install:

```bash
mkdir -p ~/.claude/skills ~/.claude/agents
for d in claude-code-skills/*/; do cp -r "$d" ~/.claude/skills/; done
cp claude-code-agents/vault-librarian.md ~/.claude/agents/    # interactive mode
chmod +x claude-code-agents/*.sh
```

**Register the QMD server.** Four of the skills search your vault through a server that Claude Code has to know about. Without it they do not fail loudly; they fall back to plain text search or skip the vault:

```bash
claude mcp add --scope user qmd -- $REPO/vault-pipeline/scripts/qmd-openrouter.sh mcp
claude mcp list      # qmd should be listed as connected
```

Use the wrapper with its full path, not `qmd mcp`: a bare `qmd` embeds your question with its small local model, which does not match your index. The name must be `qmd`, because the skills call `mcp__qmd__search`, `mcp__qmd__vector_search` and `mcp__qmd__get`. Restart Claude Code afterwards.

For the unattended librarian, add the wrapper to your crontab. It writes its own log, so no redirect is needed:

```cron
0 4 * * 2,5 $REPO/claude-code-agents/run-vault-librarian.sh
```

The wrapper runs `vault-health-collect.sh` first, then the agent with no shell, and writes a status file to `~/.local/state/ai-literature-os/cron-health/vault-librarian.json`. It assumes Linux with GNU tools. Configuration (`REPORT_DIR`, `FIX_LOG` and others) is in [`claude-code-agents/README.md`](../claude-code-agents/README.md).

`/critique` is read-only and works immediately. `/consensus-check` needs the setup in Step 8b; without it the skill is installed but fails on first call.

## Step 8b: Optional: Consensus.app integration (for `/consensus-check`)

`/consensus-check` queries [Consensus.app](https://consensus.app)'s aggregate of 200M+ peer-reviewed papers via their MCP server. Useful for claim-defensibility checking during grant prose drafting: verifying a sentence like "the literature broadly supports X" against the field aggregate, not just your curated vault. Skip this step if you don't want the third-party dependency; the other five skills work without it.

### Cost and tiers

- **No-account tier**: unlimited searches, 3 results per search, no PMIDs/DOIs in response. Works without any setup but gives degraded output.
- **Free tier** (sign up at https://consensus.app/sign-up): 30 MCP searches/month, 10 results per search, full abstracts.
- **Pro tier** (paid): 1,000 MCP searches/month, 20 results per search, study type filters, "takeaways."

The shipped skill defaults to free-tier limits (30/month, warn at 24). Pro users should edit the quota state file after first use (see below).

### Register the MCP server

```bash
claude mcp add --transport http consensus https://mcp.consensus.app/mcp
```

Verify:

```bash
claude mcp list   # should show: consensus: https://mcp.consensus.app/mcp - ✓ Connected
```

### Authenticate (OAuth)

On first `mcp__consensus__search` call, Claude Code will open the OAuth flow. The token persists in `~/.claude/.credentials.json` and auto-refreshes. **Critical caveat**: Consensus uses OAuth 2.1 with a localhost callback — there is no device-code grant — so OAuth from a pure SSH session to a headless server is non-trivial.

Two paths that work:

1. **VS Code Remote-SSH** (easiest if you already use it): when Claude Code triggers the OAuth flow, VS Code's `browser.sh` helper routes the auth URL to your local machine's browser via `code --openExternal`, and Remote-SSH auto-forwards the OAuth callback port. No `ssh -L` needed.
2. **Manual SSH port forwarding**: re-connect with `ssh -L PORT:localhost:PORT user@host` where `PORT` is the localhost port Claude Code uses for OAuth callbacks (visible in the auth URL's `redirect_uri` parameter on the first attempt). Open the auth URL on your laptop's browser; the callback tunnels back through SSH.

If neither is practical, you can run the skill at the no-account tier (3 results/search, no PMIDs) without ever authenticating. The skill detects "showing top 3" responses as the tell that auth is missing.

### Quota state file

After first invocation the skill creates `${CLAUDE_STATE_DIR:-~/.claude/state}/consensus-quota.json`:

```json
{
  "month": "YYYY-MM",
  "count": 0,
  "limit": 30,
  "warn_at": 24,
  "tier": "free-mcp"
}
```

If you're on Pro, edit `limit` to `1000`, `warn_at` to `800`, `tier` to `"pro"`. The file is hand-editable and the skill respects the values on every call. Monthly reset is automatic (the skill checks `month` against the current YYYY-MM on every invocation).

### Allowlist (if you use `settings.json` permissions)

Add `mcp__consensus__search` to your project's allowlist:

```bash
# In .claude/settings.json under "permissions.allow":
"mcp__consensus__search"
```

### Verify

In a Claude Code session, type:

```
/consensus-check [pick a specific testable claim from your area]
```

You should get a structured verdict with supporting/contradicting papers. If you see "showing top 3" instead of 10, OAuth did not complete — return to the authenticate step.

## Step 9: Scientific identity (any agent)

This is not a skill — it's a context file the agent loads at the start of a science session so it knows who it's working with (your role, lab, current grants, key terms, preferred journals). Useful regardless of which agent you use.

```bash
cp templates/scientific-identity-template.md scientific-identity.md
$EDITOR scientific-identity.md
```

Then load `scientific-identity.md` into your agent however your tool supports (Claude Code: drop it in the project context; other tools: their equivalent). The filled-in file is gitignored so your version stays local.

## Step 10: Optional: Research digest

The research digest is the discovery route into the vault. It polls PubMed, bioRxiv and NIH RePORTER weekly, scores every candidate with Claude against your research topics, stores the results in Supabase, and serves a Vercel site where you review the week and save papers. The vault pipeline above works without it.

> **Tested locally, not on Supabase itself.** `schema.sql` was applied to an empty Postgres 17 database with Supabase's three roles, under its older and its newer default permissions: visitors could only read, and the reads and writes of the site and the pipeline worked. It has not been run on a new Supabase project, so read the output when you apply it and run the checks at the end of the file.
>
> **The site is public.** Anyone with the address can see what you work on, which grants you flagged and what you saved. [`responsible-use.md`](responsible-use.md) has the list.

Each part has its own README:

- [`research-digest/pipeline/README.md`](../research-digest/pipeline/README.md): weekly flow, the topics file, adding a topic, Living Interests, run reports, triage
- [`research-digest/frontend/README.md`](../research-digest/frontend/README.md): Vercel deploy, env vars, API routes

Quick reference:

```bash
# 1. Database: apply the schema in your Supabase SQL editor.
cat $REPO/research-digest/pipeline/schema.sql

# 2. Pipeline config: copy the templates, then edit them for your field.
cd $REPO/research-digest/pipeline
cp config/topics.example.json          config/topics.json
cp config/journals-config.example.json config/journals-config.json
cp config/grants-config.example.json   config/grants-config.json
for f in prompts/*.example.txt; do cp "$f" "${f%.example.txt}.txt"; done
cp data/seed-pmids.example.json data/seed-pmids.json

# 3. Build the profile (one-time).
node scripts/build-profile.js

# 4. Dry run: prints what it would fetch and writes nothing.
node scripts/poll-journals.js
```

`config/topics.json` matters most. It holds who you are, one entry per research interest (a line for the scoring prompt plus the PubMed searches that feed it) and calibration examples; the paper-scoring prompt is built from it. The shipped example is a fictional field, and `poll-journals.js --commit` refuses to run on it. Replace all of it in this first edit. After that, change topics only with `/new-topic` or `scripts/topic-check.js` and `scripts/topic-apply.js` (see [Adding a topic](../research-digest/pipeline/README.md#adding-a-topic)).

`journals-config.json` holds journal sweeps, keyword tiers and the polling window. `grants-config.json` holds the NIH RePORTER searches and `new_awards_only`. The three prompt files cover paper summaries, grant scoring and grant summaries.

Then:

- **Frontend:** replace `YOUR_SUPABASE_URL` and `YOUR_SUPABASE_ANON_KEY` in `research-digest/frontend/app.js`, `library.js` and `grants.js`, deploy the folder to Vercel, and set `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` and `DIGEST_ADMIN_PASSWORD` there.
- **Schedule** the weekly run, the drift check and the QC from [`cron/example-crontab`](../cron/example-crontab). Set `DIGEST_ALERT_CMD` to an executable of yours if you want alerts.

Saving a paper on the digest page sets a queue flag in Supabase. The importer that reads the flag and adds the paper to your vault (for example with `add-paper.py --via digest-save`) is not shipped; see [`research-digest/frontend/README.md`](../research-digest/frontend/README.md).

## Troubleshooting first-run problems

- **`qmd: command not found`**: `bun link` did not add it to `PATH`. Try `~/.bun/bin/qmd --version`.
- **`OPENROUTER_API_KEY not set` or `VAULT_DIR not set`**: your shell did not export the env file. Load it with `set -a; source ~/.config/ai-literature-os.env; set +a` and re-run.
- **`add-paper.py` reports `BioRxiv API error`**: `api.biorxiv.org` returns "Not available" for many papers, and the script falls back to fetching the page with curl. If curl also fails, check whether your network blocks biorxiv.org. A preprint that still fails is written abstract-only and retried by the nightly sync.
- **`add-paper.py` reports `LOOKUP FAILED`**: a network or server error during the lookup. Re-run the same command later (it upgrades the abstract-only note in place), or let the nightly stub upgrade retry it.
- **`qmd update` fails with `UNIQUE constraint failed: documents.collection, documents.path`**: the patched `store.ts` is missing. Re-apply it (Step 3).
- **`qmd embed` errors with `SQLITE_CONSTRAINT_UNIQUE`**: duplicate source files in the vault. Run `check-duplicates.py --auto-resolve` first; do not run `qmd cleanup` as a first resort (it destroys the embedding cache).
- **Cluster generation produces a single huge cluster**: the vault is too small for Leiden to find structure (usually under 30 papers), or `--resolution` is too low. Try `--resolution 8.0` (what `sync-vault.sh` uses) or wait until you have more papers.
- **A `claude -p` step logs `FATAL: claude binary not found` under cron**: set `CLAUDE_BIN` in the env file to the output of `command -v claude`. See [`docs/unattended-claude.md`](unattended-claude.md).
- **Embedding cost spike**: a Pipeline Contract violation. Find the script that is writing to paper YAML repeatedly. See the Recovery section of [`ARCHITECTURE.md`](../ARCHITECTURE.md).

## Setup notes

Setup is intentionally hands-on. The system has real moving parts, and a one-command installer would hide them. Running through the install yourself is the fastest way to learn where the seams are when you adapt it.
