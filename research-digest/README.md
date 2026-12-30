# `research-digest/`

Optional weekly literature triage system. Polls PubMed, bioRxiv, and NIH Reporter for relevant papers and grants; scores every candidate with Claude against your research interests; stores results in Supabase; serves a Vercel-deployed site where you browse the week, save papers with one click (which also queues them for your vault), and keep a page of curated picks. The whole site is public, not only the picks; [`docs/responsible-use.md`](../docs/responsible-use.md) lists what it shows about you.

Your research interests are data, not code: `pipeline/config/topics.json` holds one entry per topic (a line in the scoring prompt plus the PubMed searches that feed it). A monthly job compares what you actually read and save with those topics and proposes, on the digest page, to add a topic you keep reading about or to fade one you never save from. You click Add or Keep; the next weekly run applies it. This is "Living Interests".

The whole system is **optional**: the vault pipeline (in `vault-pipeline/`) works without it.

## Components

```
research-digest/
├── pipeline/   Cron jobs (Node, no npm deps): weekly poll + score + write,
│               weekly QC, monthly interest-drift check, topic tools
└── frontend/   Static site + Vercel API routes: reads Supabase, admin actions
```

- [`pipeline/README.md`](pipeline/README.md): weekly flow, setup, the topics file, **adding a topic**, Living Interests, run reports, triage, lessons learned
- [`frontend/README.md`](frontend/README.md): pages, Vercel deploy, API routes, one-click save, the suggestion card

## What you need to run this

- A [Supabase](https://supabase.com) project (free tier is fine)
- A [Vercel](https://vercel.com) deploy of `frontend/` (free tier is fine)
- An OpenRouter account for embeddings
- The Claude CLI (`claude -p`) logged in with a subscription, or an Anthropic API key, for scoring and summaries
- Cron (or any scheduler) for three jobs: the weekly run, the weekly QC, and the monthly drift check

## Setup quick reference

1. **Database:** apply [`pipeline/schema.sql`](pipeline/schema.sql) to a fresh Supabase project. It creates the tables, the `public_papers` view, the unique indexes, the RLS policies and the permissions of each role.
2. **Pipeline config** (in `pipeline/`):
   ```bash
   cp config/topics.example.json          config/topics.json
   cp config/journals-config.example.json config/journals-config.json
   cp config/grants-config.example.json   config/grants-config.json
   for f in prompts/*.example.txt; do cp "$f" "${f%.example.txt}.txt"; done
   cp data/seed-pmids.example.json data/seed-pmids.json
   ```
   Edit each for your field. `topics.json` matters most: who you are, one topic per research interest with a prompt line (what counts, what is LOW relevance) and its PubMed searches, and calibration examples from your own field. The shipped example is a fictional exercise physiologist who studies muscle aging; replace all of it. After this first edit, change topics only with `scripts/topic-check.js` and `scripts/topic-apply.js` (see [Adding a topic](pipeline/README.md#adding-a-topic)).
3. **Build the profile:** `node pipeline/scripts/build-profile.js` (one-time).
4. **Environment:** put `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `OPENROUTER_API_KEY` and `CLAUDE_BIN` in `~/.config/ai-literature-os.env` (full list in the pipeline README).
5. **Frontend:** replace `YOUR_SUPABASE_URL` and `YOUR_SUPABASE_ANON_KEY` in `frontend/app.js`, `library.js` and `grants.js`. Deploy to Vercel; set `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `DIGEST_ADMIN_PASSWORD` (and optionally `TOPIC_SUGGESTIONS_ENV=test` on Preview).
6. **Schedule** (local time, example):
   ```
   0 4 * * 0   $REPO/research-digest/pipeline/bin/research-digest.sh  >> $LOG_DIR/research-digest.log 2>&1
   0 9 * * 0   $REPO/research-digest/pipeline/bin/interest-drift.sh   >> $LOG_DIR/interest-drift.log 2>&1
   15 9 * * 0  $REPO/research-digest/pipeline/bin/digest-qc.sh        >> $LOG_DIR/digest-qc.log 2>&1
   ```
   `bin/research-digest.sh` runs the steps in the right order (apply accepted topics, poll and score papers, poll and score grants, prune old run folders). Set `DIGEST_ALERT_CMD` to an executable of yours to receive alerts from the QC, the topic apply and the drift check.

## Reliability features

- **Run-scoped artifacts.** Each run writes to `pipeline/runs/<timestamp>/`, including a snapshot of `topics.json`, so one run scores under one configuration.
- **Seen-state on success only.** PMIDs are marked seen only after the Supabase upsert succeeds; an aborted run leaves dedup state untouched and the next run retries.
- **Retry queue.** Candidates whose scoring failed or came back invalid are persisted before scoring and re-scored first next run, independent of the 10-day polling window.
- **Validated, fail-closed scoring.** Each LLM response must contain exactly the expected ids with scores in range; abort thresholds stop the run before any write if too many batches fail.
- **Zero-tool LLM calls.** Every `claude -p` call runs with no built-in tools and no MCP servers, and titles and abstracts are marked as untrusted content.
- **Fail-closed topics.** A malformed `topics.json`, or a search without a prompt line, stops the run before anything is fetched or written.
- **Weekly QC** checks that the run landed in Supabase and reports Healthy / Warning / Broken.
- **Safe rendering.** The site escapes every pipeline-written string and runs stored summary HTML through a strict allowlist sanitizer.
- **Tests.** `npm test` in `pipeline/` (160 tests) and `frontend/` (95 tests), node:test, no network, no keys, under a second each.

## When to skip this entirely

If your literature triage already works (Endnote alerts, Google Scholar, RSS, etc.) and you don't need a curated weekly digest, you can ignore this directory. The vault pipeline (`../vault-pipeline/`) is the load-bearing part of the repo; this is a downstream extension.

The vault-librarian agent (`../claude-code-agents/vault-librarian.md`) has an optional Section 8 that audits research digest run reports; that section runs only if you've wired up the digest.
