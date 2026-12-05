---
name: new-topic
description: Add a research interest to the weekly research digest (one or more PubMed searches plus a FOCUS AREAS prompt line in research-digest/pipeline/config/topics.json), or fade or retire an existing one. Use when the user says "add this topic to the digest", "make the digest follow X", "new digest topic", "add a weekly search for X", "stop following X", "lower priority for X", or after a deep-dive session surfaces a theme the digest does not cover, or after the user accepts a suggested topic and wants it refined. NOT for adding individual papers to the vault (use /add-papers) or for searching the literature (use /science-search).
allowed-tools: Bash(*), Read, Write, Glob, Grep, mcp__qmd__search, mcp__qmd__vector_search
---

# /new-topic: add, fade or retire a research digest topic

Interactive: run in the main session (not forked), because the user reviews the numbers and decides. Never write `topics.json` by hand; `topic-apply.js` is the only writer.

Paths (`P` = your clone's `research-digest/pipeline`):

- `P/config/topics.json`: the topics file (read it first). If it does not exist yet, the user copies `P/config/topics.example.json` to it and replaces the example topics with their own. Each topic has `id`, `label`, `status` (`active` | `fading` | `retired`), an optional `promptLine` (one FOCUS AREAS bullet in the scoring prompt), `searches[]` of `{label, term}` (PubMed queries), optional `calibration[]` lines, and a `history[]` written by `topic-apply.js`.
- `P/scripts/topic-check.js`: volume, coverage, sample scoring and warnings for a draft. Writes nothing but its own JSON under `P/data/topic-checks/`.
- `P/scripts/topic-apply.js`: add / edit / fade / retire / reactivate under a lock, with an `opId` and before/after content hashes in the topic's history.
- `P/scripts/poll-journals.js --only <topic-id> --since YYYY-MM-DD`: optional digest backfill (dry run first).

Environment for the check: `set -a; source ~/.config/ai-literature-os.env; set +a; export CLAUDE_BIN=$(command -v claude)`. The check makes about 30 PubMed calls and 3 to 4 Claude calls (zero tools), 1 to 2 minutes. Supabase is read-only and optional.

## Steps

1. **Take the topic in the user's words**, plus optional anchor papers: vault files (read their frontmatter for `pmid`) or PMIDs from a deep dive. Anchors are papers the search must catch. Aim for 5 to 15; fewer is fine.

2. **Draft the searches and the prompt line.** Write `draft.json` in a scratch directory:

   ```json
   { "id": "slug-like-this", "label": "Human-readable label",
     "promptLine": "One FOCUS AREAS bullet: what counts, and what is LOW relevance.",
     "searches": [ { "label": "Short unique label", "term": "PubMed [tiab] query" } ],
     "calibration": [ "\"Example title\" -> Relevance: 7.0, Surprise: 4.0" ] }
   ```

   - **Use the field's own vocabulary.** Papers often avoid the headline term: a "sarcopenia" topic shows up as "age-related muscle loss" or "dynapenia" in clinical papers and as "muscle atrophy in aged mice" in animal work. Run vault searches (`mcp__qmd__search`, `mcp__qmd__vector_search`) on the anchors' key findings and read two or three abstracts for the terms they actually use.
   - **Prefer a broader search and let the prompt line filter.** Search terms rarely separate the work you want from adjacent work cleanly, and an exclusion can remove exactly the paper you care about. Put explicit inclusion and exclusion wording in the prompt line instead.
   - **A search needs a prompt line.** For an active topic, a search without one is refused: its papers would score low and be marked seen forever. A prompt line with no search is allowed (the bullet shapes scoring of papers other searches find).
   - Search labels must be unique across `topics.json`.

3. **Run the check:**

   ```bash
   cd P && node scripts/topic-check.js --draft /path/to/draft.json --known 11111111,22222222 [--pending-from-supabase]
   ```

   `--pending-from-supabase` counts other accepted-but-unapplied suggestions against capacity; drop it if Supabase is not configured. `--no-llm` gives a volume-only pass while you iterate on the search term.

4. **Show the user** a readable summary: weekly volume (and the 26-week trend), which anchors the searches cover and which they miss, the random-sample score distribution (how many at or above 3.0 and 4.5, the top titles with reasons), the anchor scores, the projected candidates on the first poll against the 400 warning and the 500 per-run embedding cut (candidates beyond the cut are dropped after being marked seen, so they never return), and every warning. Revise the draft and re-run if the user wants. Warnings must be visible here; the user can still accept with eyes open.

5. **On the user's OK, apply:**

   ```bash
   cd P && node scripts/topic-apply.js add --draft /path/to/draft.json --by <name>
   ```

   For an existing topic: `fade --topic <id>` (prompt line moves under the fading heading; searches keep running), `retire --topic <id>` (out of the prompt and the searches), `reactivate --topic <id>`, or `edit --topic <id> --patch patch.json`. `--dry-run` previews any of them. The command prints the history entry (`opId`, `before`, `after`). Then `cd P && npm test`: the golden tests render a frozen copy of the example config, so they should still pass; a failure means something changed how prompts or searches are rendered. Keep the check's JSON output with your notes (it records the seed, sample, prompt hash and scores).

6. **Offer a digest backfill, default no.** A backfill only puts past papers on the digest page; for the vault, use `/add-papers`. If the user wants one:

   ```bash
   cd P && DIGEST_RUN_DIR=runs/$(date +%Y%m%dT%H%M%S)-backfill-<id> node scripts/poll-journals.js --only <id> --since YYYY-MM-DD
   ```

   That dry run prints "New papers found: N". State N against the 500-candidate embedding cut before re-running with `--commit --score`, then run `node scripts/score-with-claude.js papers` with the same `DIGEST_RUN_DIR`.

7. **Record** the change in the user's notes: date, topic, weekly volume, anchor coverage, sample pattern, backfill yes or no. `topics.json` itself keeps the machine history.

## Guardrails

- Never edit `config/topics.json` directly, never bypass `topic-apply.js`, never run `score-with-claude.js` outside a backfill run directory.
- `topic-check.js` caps itself at 6 Claude calls per check; do not loop it in a script.
- Do not apply a change while the weekly digest run is running or about to start. Each run snapshots `topics.json` once at its start; a change applied mid-run is not seen until the following week, and a change applied by a step inside the run itself can miss that run's scoring.
- `config/topics.json` is gitignored in the public repository so a fork never publishes your interests. In a private fork, commit it: its history entries are the audit trail.
