# Research Digest: Pipeline

Weekly literature triage. Polls PubMed (journal sweeps + keyword searches), bioRxiv, and NIH Reporter; embeds candidates against a research profile; scores every candidate with Claude (`claude -p`, Sonnet by default, zero tools) for relevance and surprise; summarizes those at relevance 3.0 and above; writes to Supabase. The site shows relevance 4.5 and above expanded and the rest of each week behind an expander. The companion frontend reads from Supabase live, so no redeploy is needed for data updates.

Your research interests live in one data file, `config/topics.json`: each topic is a line in the scoring prompt plus the PubMed searches that feed it. A monthly job notices when your reading drifts away from those topics and proposes a change on the digest page ("Living Interests"). Nothing changes the file except `scripts/topic-apply.js`.

## Weekly flow

```
Weekly cron (bin/research-digest.sh, e.g. Sunday 04:00)
  │
  ├── Step 0: topic-apply.js --from-supabase
  │   ├── applies topic suggestions you accepted on the digest page to config/topics.json
  │   ├── runs with DIGEST_RUN_DIR unset (see "Lessons" below), 180 s timeout
  │   └── never stops the run; on failure the run uses the last valid topics.json
  │
  ├── Step 1: poll-journals.js --commit --score
  │   ├── snapshots config/topics.json into the run dir (one configuration per run)
  │   ├── PubMed: journal sweeps + each topic's searches, Entrez-date window (10 days), 500 per search
  │   ├── bioRxiv: every page of the window (30 records per call), latest version per DOI,
  │   │   keyword pre-filtered (keyword tiers in journals-config.json)
  │   ├── Dedup against data/seen-pmids.json
  │   └── Embed via OpenRouter + rank against the profile (top 500 kept; a binding cut is logged)
  │
  ├── Step 2: score-with-claude.js papers
  │   ├── this run's candidates + active items from data/retry-queue.json
  │   ├── persists the working set to the retry queue BEFORE scoring
  │   ├── batches of 15 → claude -p; each response validated (exactly the expected ids,
  │   │   finite scores in 1-10); missing or invalid items stay queued
  │   ├── selection: relevance ≥ 3.0, ranked by relevance alone
  │   ├── batched summaries (2-sentence summary + "why it matters")
  │   ├── upsert to digest_papers, then release written items from the retry queue
  │   └── commit the staged seen-set → data/seen-pmids.json (only on success)
  │
  ├── Step 3: poll-grants.js --commit --score (NIH Reporter; new awards only by default)
  └── Step 4: score-with-claude.js grants (relevance ≥ 5.0; same retry/validation contract)

Weekly QC (bin/digest-qc.sh, a few hours later)
  └── digest-qc.js: did this week's run land in Supabase? Healthy / Warning / Broken

Monthly drift check (bin/interest-drift.sh, scheduled weekly, runs once a month)
  └── interest-drift.js: proposes "add a topic" / "fade a topic" cards for the digest page
```

## File layout

```
bin/
  research-digest.sh      The weekly run (Steps 0-4 + run-folder pruning)
  digest-qc.sh            Weekly QC wrapper; alerts on Warning/Broken
  interest-drift.sh       Monthly drift wrapper (schedule weekly; it self-gates)
config/
  topics.example.json     Research interests as data: prompt lines, PubMed searches, calibration
  journals-config.example.json   Journal sweeps, keyword tiers, polling window
  grants-config.example.json     NIH Reporter searches, keyword tiers, new_awards_only
  empty-mcp.json          Empty MCP server list for zero-tool `claude -p` calls
prompts/
  summary-prompt.example.txt, grant-scoring-prompt.example.txt, grant-summary-prompt.example.txt
scripts/
  topics.js               Loader/renderer for topics.json: fail-closed validation, loadCanonical
                          (writer) vs loadForRun (per-run snapshot), buildScoringPrompt,
                          buildPubmedSearches, contentHash, scoringVersion, discoveryVersion
  poll-journals.js        PubMed + bioRxiv fetch, keyword scoring, embedding; --since, --only
  poll-grants.js          NIH Reporter fetch, new-award filter, same embedding pipeline
  score-papers.js         Embedding, CONFIG, selection; SCORING_PROMPT rendered from topics.js
  score-with-claude.js    claude -p scoring/summaries, validation, retry queue, Supabase upsert,
                          seen-set commit on success
  claude-p-args.js        Zero-tool flags + untrusted-content markers shared by every claude -p call
  retry-queue.js          Durable retry state for unscored candidates (atomic writes, lock, parking)
  supabase-client.js      Supabase REST client, field mapping, batch upsert
  digest-run.js           Run-dir + pending-seen-set helpers
  text-utils.js           HTML entity decoding at ingest
  build-profile.js        Builds the embedding profile from seed PMIDs
  topic-check.js          Validate a draft topic: volume, coverage, sample scoring, warnings
  topic-apply.js          The only writer of topics.json (flock, opId history, atomic rename)
  topic-apply-supabase.js Step 0 worker: apply accepted topic_suggestions rows
  interest-drift.js       Monthly drift detector → topic_suggestions rows
  digest-qc.js            Weekly QC of the run against Supabase
  digest-stats.js         Read-only stats: save rate by score bin and source, threshold what-if,
                          AUC, recent batches, save events, vault outcomes, miss audit
  notify.js               One alert hook for unattended jobs (DIGEST_ALERT_CMD)
  backfill-entities.js    One-off: decode HTML entities in rows written by older versions
  backfill-grant-types.js One-off: recompute digest_grants.is_new from the application type
  *.test.js               node:test suites (npm test)
tests/fixtures/           Frozen example topics + golden renders + test journals config
data/                     Persistent state (gitignored when filled in): seen-*.json,
                          retry-queue.json, topic-checks/, drift-runs.json, digest-qc/
embeddings/               Generated; gitignored
runs/<timestamp>/         Per-run artifacts incl. the topics.json snapshot; pruned after 56 days
schema.sql                Supabase schema: tables, view, indexes, RLS
```

## Setup

1. **Create a Supabase project** (free tier is fine) and apply `schema.sql` in the SQL editor.
2. **Environment** in `~/.config/ai-literature-os.env` (the wrappers source it; override with `DIGEST_ENV_FILE`):

   ```
   SUPABASE_URL=https://<your-project>.supabase.co
   SUPABASE_SERVICE_KEY=<sb_secret_... key>
   OPENROUTER_API_KEY=<key>
   CLAUDE_BIN=/absolute/path/to/claude          # cron has a minimal PATH
   # optional
   DIGEST_MODEL=sonnet                           # model alias for claude -p
   DIGEST_EFFORT=medium
   DIGEST_SCORING_ABORT_THRESHOLD_PCT=50
   DIGEST_SUMMARY_ABORT_THRESHOLD_PCT=50
   DIGEST_ALERT_CMD=/path/to/your-alert-script   # receives NAME and DESCRIPTION
   TOPIC_SUGGESTIONS_ENV=production
   NAV_DIR=/path/to/your/nav                     # for interest-drift (clusters, date sidecar)
   ```

   `claude -p` uses the Claude CLI's own login (a subscription) or `ANTHROPIC_API_KEY`.

3. **Customize for your field.** Copy each example and edit:

   ```bash
   cp config/topics.example.json   config/topics.json
   cp config/journals-config.example.json config/journals-config.json
   cp config/grants-config.example.json   config/grants-config.json
   for f in prompts/*.example.txt; do cp "$f" "${f%.example.txt}.txt"; done
   cp data/seed-pmids.example.json data/seed-pmids.json
   ```

   `topics.json` is the important one: `researcherHeader` (who you are), one topic per research interest (a prompt line saying what counts and what is LOW relevance, plus the PubMed searches that find it), and calibration examples from your own field. Hand-edit it once now; after that, change it only through `topic-apply.js` (next section).

4. **Build the embedding profile** (one-time): `node scripts/build-profile.js`.
5. **Dry run:** `node scripts/poll-journals.js` and `node scripts/poll-grants.js` print what they would fetch and write nothing. `poll-journals.js --commit` refuses to run on the shipped example topics.
6. **Schedule** the three wrappers (crontab lines are in each script's header). Run the QC and drift jobs a few hours after the weekly run.

## Topics file

`config/topics.json` (shape: see `config/topics.example.json`). Top level: `version` (1), `researcherHeader`, `calibrationHead`, `calibrationTail`, `fadingHeading`, `topics[]`. Each topic: `id`, `label`, `status` (`active` | `fading` | `retired`), optional `promptLine`, `searches[]` of `{label, term, order}`, optional `calibration[]`, `origin`, `added`, `history[]`.

- **Ordering is explicit.** Prompt bullets follow `topics[]` order; searches run in integer `order` across all topics (first-discovery source attribution follows it); topic calibration lines sit between `calibrationHead` and `calibrationTail`.
- **Lifecycle.** `fading`: the prompt line moves under `fadingHeading` ("rarely merit more than 5"), searches keep running. `retired`: out of the prompt and the searches.
- **Fail closed.** `topics.js` validates the whole file (schema, unique ids, unique search labels and orders, non-empty strings) and renders both outputs before returning. `poll-journals.js` loads it before any fetch, so a bad file aborts the run before anything is written. An **active** topic with searches but no `promptLine` is refused: its papers would score low and be marked seen forever. Override with `"allowNoPromptLine": true` only on purpose.
- **One configuration per run.** Consumers call `loadForRun()`, which snapshots the validated file to `$DIGEST_RUN_DIR/topics.json` on first use; `score-with-claude.js` scores against that snapshot even if the file changes mid-run. The writer (`topic-apply.js`) reads the canonical file and never a snapshot.
- **Versions in every run report**: `topicsHash` (sha256 of the file with every `history` removed), `scoringVersion` (prompt + CONFIG) and `discoveryVersion` (searches + journal sweeps). Metadata-only edits (label, origin, history) change none of them.
- **Not in the file:** journal sweeps and keyword tiers (`journals-config.json`) and the grants prompts (`prompts/grant-*.txt`).
- `config/topics.json` is gitignored in this repo so a public fork never publishes your interests. In a private fork, track it: its `history` entries are the record of every change.

## Adding a topic

Never edit `topics.json` by hand once it is in use. The process:

1. **Draft** the topic in your own words plus 5 to 15 anchor PMIDs (papers the search must catch). Write `draft.json`:

   ```json
   { "id": "tendon-aging", "label": "Tendon aging",
     "promptLine": "Tendon aging and adaptation to loading: mechanism and training studies are relevant; injury registry surveys are LOW relevance.",
     "searches": [ { "label": "Tendon aging", "term": "tendon[tiab] AND (stiffness[tiab] OR loading[tiab]) AND (aging[tiab] OR older[tiab])" } ],
     "calibration": [ "\"Example title\" -> Relevance: 7.0, Surprise: 4.0" ] }
   ```

   Look for the field's own vocabulary (clinical and animal work often avoid the headline term: a sarcopenia paper may only say "age-related muscle loss" or "dynapenia"). Search terms rarely separate mechanism from epidemiology or surveys; prefer a broader search and let the prompt line do the filtering with explicit "LOW relevance" wording. Search labels must be unique across the file.

2. **Check it** (about 30 PubMed calls and up to 6 LLM calls):

   ```bash
   node scripts/topic-check.js --draft draft.json --known 11111111,22222222 [--pending-from-supabase]
   ```

   It reports the weekly volume over 26 weeks (Entrez date, deduplicated), which anchors the searches cover (an esearch error counts as `unknown`, never `uncovered`), how a seeded random sample of 45 hits plus the anchors score under the draft prompt, and warnings: unbalanced parentheses, more than 100 or fewer than 1 paper a week, a search with no prompt line, and projected intake over 400 against the irreversible 500 embedding cut. Use `--no-llm` for a volume-only pass while iterating on the term. The full output goes to `data/topic-checks/`.

3. **Apply** when the numbers look right:

   ```bash
   node scripts/topic-apply.js add --draft draft.json --by yourname
   ```

   Other operations: `fade --topic <id>`, `retire --topic <id>`, `reactivate --topic <id>`, `edit --topic <id> --patch patch.json`. Every write runs under `flock` on `config/topics.lock`, re-validates, writes `topics.json.tmp` and renames, and appends `{date, change, by, opId, before, after}` to the topic's history. Re-running with the same `--op-id` is a no-op. Do not apply while the weekly run is in progress.

4. **Optional backfill.** New searches only look forward. To put earlier papers on the digest page, dry-run first and check the count against the 500 cut:

   ```bash
   DIGEST_RUN_DIR=runs/$(date +%Y%m%dT%H%M%S)-backfill node scripts/poll-journals.js --only tendon-aging --since 2026-08-01
   # then add --commit --score, and run score-with-claude.js papers with the same DIGEST_RUN_DIR
   ```

## Living Interests: the monthly drift check and the page card

`scripts/interest-drift.js` asks once a month whether the digest still follows your interests.

- **Inputs.** Your vault's recent manual adds (a date-added sidecar, `$NAV_DIR/_added-dates.json` or `DIGEST_ADDED_DATES`; format in the script header), the vault's topic clusters (`$NAV_DIR/_topic-*.md` from `vault-pipeline/scripts/cluster-vault-graph.py`), the digest tables, and previous decisions in `topic_suggestions`.
- **Add trigger.** Three or more papers you added in the last 90 days, in one cluster, that no current search, journal sweep, or previously declined draft would catch. The LLM drafts a topic (zero tools, staged input), `topic-check.js` validates it with those papers as anchors, and only drafts with no warnings and at least 2 anchors covered become suggestions.
- **Fade trigger.** An active topic whose papers you reviewed on the page (shown at 4.5 or above in weeks you marked "Done reviewing") 10 or more times over at least 180 days, with no saves and no matching manual adds.
- **Caps.** 2 add and 1 fade suggestion a month, 16 LLM calls. Pending suggestions expire after 60 days. A failure raises the alert `Research digest - interest drift failed (<month>)`.
- **The ask.** The digest page shows at most two pending suggestions to the admin as a card: Add / Not now / Never, or Fade / Keep / Never ask (frontend `lib/topic-card.js`, `/api/topic-decision`).
- **The apply.** Next week's Step 0 applies accepted rows through `topic-apply.js`, after re-checking them (draft hash, parentheses, prompt line, no id or label collision, a fade's target unchanged). A row that no longer fits is marked `stale` with the reason and raises an alert; it never overwrites. So an Add clicked on Tuesday is live from the next weekly run.
- `--dry-run` writes nothing anywhere; `--no-llm` stops before any LLM call; `--force` ignores the once-a-month check. `TOPIC_SUGGESTIONS_ENV` scopes every query, so a preview deployment set to `test` never sees or decides production rows.

## Reliability features

- **Run-scoped artifacts.** Each run gets `runs/<YYYYMMDDTHHMMSS>/` with `embedded-papers.json`, `embedded-grants.json`, `pending-seen-*.json`, the `topics.json` snapshot and `run-report.json`.
- **Seen-state on success only.** PMIDs and grants are marked seen only after the Supabase upsert returns success. A crash or abort leaves `data/seen-*.json` untouched, so the next run re-polls those candidates.
- **Retry queue.** A 10-day polling window means a candidate lost to a failed batch is out of the window by next week. Recoverable work is persisted in `data/retry-queue.json` before scoring and re-scored first next run; an item leaves only after a valid below-threshold score or an acknowledged upsert. After 4 failed attempts an item is parked (kept and reported, not re-sent).
- **Response validation.** A scoring response must contain exactly the expected ids with finite scores in 1 to 10. Anything else is a failed attempt, never a zero.
- **Fail-closed scoring.** `DIGEST_SCORING_ABORT_THRESHOLD_PCT` and `DIGEST_SUMMARY_ABORT_THRESHOLD_PCT` (default 50) abort the run before any Supabase write when too many batches fail.
- **Zero-tool LLM calls.** Every `claude -p` call passes `--tools ""`, an empty `--mcp-config` with `--strict-mcp-config`, and `--permission-prompts none` (`claude-p-args.js`), and wraps titles and abstracts in untrusted-content markers. The model can only read the prompt and answer.
- **Entities decoded at ingest.** PubMed XML entities (`&#xf3;`, `&amp;`) are decoded once (`text-utils.js`); the site escapes everything it renders.

## Run-report event types

`run-report.json` is appended to during the run. `result` values:

| `result` | Meaning |
|---|---|
| `success` | Stage completed; all batches succeeded; Supabase upsert returned 2xx. |
| `partial` | Some batches failed, some items were missing or invalid, or the retry queue kept items. The run continued and wrote to Supabase. `scoringFailed`/`scoringMissing`/`scoringInvalid`/`retryQueue` say why. Retained items are re-scored next run; parked items need a look. A single invalid score now and then is normal. |
| `abort` | Failure rate exceeded the threshold. No Supabase write; seen-state uncommitted. `reason` is `scoring_failure_rate` or `summary_failure_rate`. |
| `nothing-to-score` | No candidates and no active retries. |
| `no-new-papers` | Poll stage only: nothing new in the window. |
| `no-grants-passed-threshold` | Grants stage only: scoring succeeded, no grant cleared the bar. Seen-set still committed. |
| `supabase-unconfigured` | Env vars missing. Exit non-zero, no commit. |

Poll events also carry `sources` (new candidates per channel), `embeddingTruncated`, `biorxiv` (`pages`, `total`, `records`, `unique`, `revisions`, `alreadySeen`, `lowFiltered`, `survivors`, `complete`, `error`), `pubmedWindow`, `pubmedTruncated`, `topicsHash`, `scoringVersion`, `discoveryVersion`. Score events carry the model ids actually used and the CLI cost.

## Triage after a run

```bash
ls -lt runs/ | head -3
cat runs/<latest>/run-report.json
```

Look for `"result": "success"` (or `partial` with a small `scoringInvalid`) and `"seenCommitted": true` for both papers and grants. If either failed, the run folder remains for inspection and `data/seen-*.json` is unchanged from its previous timestamp. `bin/digest-qc.sh` does this check against Supabase for you each week: exit 0/1/2 = Healthy/Warning/Broken. It is judged from the run report, not row age, because most weeks no grant clears the threshold.

## Stats

`scripts/digest-stats.js` is read-only (Supabase GET with `Range` paging, vault frontmatter read). It matches saved library rows to digest rows by library id, PMID, normalized DOI, then DOI slug, and reports save rate by LLM relevance bin and by source, a display-threshold what-if, AUC per score, rows below 3.0 or unscored, recent batches, save events, and vault outcomes. `--misses [DAYS]` classes every vault paper that entered PubMed in the window as shown, stored below the display cutoff, scored below 3.0, or never fetched; never-fetched papers are run against the current searches, so "a search matches" points at an intake bug and "no search matches" at a topic you do not cover. Use it before you change thresholds or add topics.

## Lessons from running it (October to November 2026)

- **bioRxiv paging.** The details API returns at most 30 records per call; the 4th URL segment is the output format, not a page size. A loop that asked for 100, got 30 and stopped saw about 1% of preprints for months. Page by records returned until the reported total, retry each page, log completeness.
- **Window on Entrez date.** With `datetype=pdat`, papers whose listed date predates indexing (issue-month dates, late indexing) fell outside every weekly window and were never fetched: about a third of matching papers in one audit. `datetype=edat` plus the seen-set fixes it.
- **A journal sweep can silently match nothing.** `"Full Journal Title"[journal]` returned zero for one journal for months; the MEDLINE abbreviation with `[ta]` works. Check each sweep returns hits.
- **A search needs its prompt line.** A new search without a matching FOCUS AREAS line scores its papers low, and they are marked seen forever. `topics.js` refuses it.
- **Never let the apply step create the run snapshot.** In November 2026 a run missed the topic its own Step 0 had just applied: loading the apply worker pulled in the scoring module, which snapshotted the pre-apply `topics.json` into the run dir, and later steps reused that snapshot. Fixed twice: the wrapper unsets `DIGEST_RUN_DIR` for Step 0, and `topic-check.js` loads its heavy modules lazily. A regression test covers it.
- **PostgREST returns at most 1,000 rows per request.** Every reader pages with `Range` headers and reads `Content-Range` for the total; otherwise the tail of a large table silently disappears.
- **Supabase keys.** Use one server-side key variable (`SUPABASE_SERVICE_KEY`, an `sb_secret_...` key or the legacy service_role JWT) and never fall back to an anon or publishable key. A script that reads `ANON_KEY || SERVICE_KEY` picks the anon key whenever both are set, and after a key rotation that failed with 401 for six nights while looking like an expired service key.
- **Grants: "new" means a new award.** RePORTER's `is_new` is true for any award notice in the fiscal year, so year-3 continuations showed as new. The application type (first digit of `project_num`) and the support year decide it now.
- **Relevance alone ranks best.** On about 1,700 stored papers, LLM relevance alone predicted saves best (AUC 0.87; relevance+surprise 0.86; surprise 0.65; embedding 0.71). The surprise-driven wildcard slot fired twice in that time and was removed; surprise is still stored. The embedding stage is a pre-filter, not a ranker.

## Tests

```bash
npm test     # node --test scripts/*.test.js
```

Pure-function and stubbed tests, no network, no API keys, no database, under a second: abort thresholds, response validation, the retry queue, selection, entity decoding, grant application types, bioRxiv paging against a stub API, the PubMed URL window, the topics loader (fail-closed cases, golden renders of the frozen example, the per-run snapshot), topic-check helpers and sample scoring against a stub, topic-apply (atomic writes, idempotent opIds, concurrent CLI writers under flock), the Step 0 worker against a mocked Supabase client (including the snapshot regression), the drift detector through a whole month with a fake IO layer, the QC report, the stats math, and one end-to-end `score-with-claude.js` run with a stub `claude` binary that also checks every call carries the zero-tool flags. Tests read `tests/fixtures/`, never your `config/topics.json`.

## Supabase tables

| Table | Purpose | Reader | Writer |
|-------|---------|--------|--------|
| `digest_papers` | Scored papers | frontend (anon key) | this pipeline (service key) |
| `digest_grants` | Scored grants | frontend (anon key) | this pipeline (service key) |
| `papers` | Saved library | frontend via `public_papers` view; `digest-stats.js` | frontend `/api/save` |
| `dismissed_batches` | "Done reviewing" weeks | frontend; `interest-drift.js` (reviewed exposures) | frontend `/api/dismiss-batch` |
| `flagged_grants` | Admin grant flags | frontend | frontend `/api/flag-grant` |
| `save_events` | One row per save click | `digest-stats.js` | frontend `/api/save` |
| `topic_suggestions` | Monthly add/fade suggestions | frontend admin routes; Step 0 | `interest-drift.js` (insert); `/api/topic-decision`, Step 0 (conditional PATCH) |

DDL, RLS and permissions in `schema.sql`. Visitors can only read, and the service key gets only what this table lists. A new table, view, sequence or function needs its own `REVOKE ALL` and `GRANT` lines there; `scripts/schema-permissions.test.js` fails without them.
