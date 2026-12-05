# Customization

The repo is opinionated about one researcher's workflow. Adapting it to yours mostly means editing a small set of configuration points. Most of them are gitignored (`config/*.json`, `prompts/*.txt`, `data/seed-pmids.json`, `scientific-identity.md`), so your private versions never land in a fork by accident.

## Required customizations (won't work without these)

| File | What to change |
|---|---|
| `~/.config/ai-literature-os.env` (from `.env.example`) | Paths and API keys. Everything else in the file is optional and lists its default. |
| `templates/scientific-identity-template.md` → your own `scientific-identity.md` (uncommitted) | Your role, lab, current grants, key terms, preferred journals, collaboration style |

For the research digest, also:

| File | What to change |
|---|---|
| `research-digest/pipeline/config/topics.example.json` → `topics.json` | Who you are (`researcherHeader`), one topic per research interest (a scoring-prompt line saying what counts and what is LOW relevance, plus the PubMed searches that feed it), and calibration examples from your field. The paper-scoring prompt and the topic searches are built from this file. Replace the whole example once by hand; after that use `/new-topic` or `topic-check.js` and `topic-apply.js`. |
| `research-digest/pipeline/config/journals-config.example.json` → `journals-config.json` | Journal sweeps, bioRxiv keyword tiers, polling window |
| `research-digest/pipeline/config/grants-config.example.json` → `grants-config.json` | NIH RePORTER searches, keyword tiers, `new_awards_only` |
| `research-digest/pipeline/prompts/*.example.txt` → `*.txt` (3 files) | Paper summary, grant scoring and grant summary prompts |
| `research-digest/pipeline/data/seed-pmids.example.json` → `seed-pmids.json` | The 50 to 100 seed papers used to build your profile embedding (Core / Methods / Adjacent) |
| `research-digest/frontend/app.js`, `library.js`, `grants.js` | Replace `YOUR_SUPABASE_URL` and `YOUR_SUPABASE_ANON_KEY` before deploying. |

## Strongly recommended customizations

| File | What to change |
|---|---|
| `claude-code-agents/vault-librarian.md` | The cluster-quality observations and threshold notes. The shipped version is generic. |
| Your fix log (`$FIX_LOG`) | Start one. The librarian reads it first and tags known issues instead of re-raising them. |
| `cron/example-crontab` | Schedules. Adjust to your timezone, keeping the ordering rules. |

## Optional customizations

| Where | What to change |
|---|---|
| `QMD_EMBED_MODEL`, `EMBEDDING_DIMS` (env file) | Embedding model. Default `google/gemini-embedding-2-preview`, 3072 dimensions. **If you change it, re-tune `relate-papers.sh`'s `MIN_SCORE`** and re-embed everything that shares the vector space, including the digest profile (`DIGEST_EMBED_MODEL`) and PaperQA2 (`PQA_EMBEDDING_MODEL`). |
| `relate-papers.sh --min-score` | Neighbor threshold. Default 0.83, calibrated for the current model. |
| `LEIDEN_RESOLUTION`, `SOFT_PERCENTILE` (env file) | Clustering. Defaults 8.0 and 50 give about 50 communities on a vault of about 1,200 papers. A **lower** percentile tightens the related lists; raise the resolution for more, smaller clusters. |
| `INTEGRATE_MODEL`, `LIBRARIAN_MODEL`, `DIGEST_MODEL`, `PQA_LLM`, `PQA_SUMMARY_LLM` (env file) | Models for tagging, the librarian, digest scoring and PaperQA2. |
| `DIGEST_RELEVANCE_THRESHOLD`, `DIGEST_GRANT_RELEVANCE_THRESHOLD` (env file) | What the digest stores. Defaults 3.0 and 5.0. Run `scripts/digest-stats.js` before changing them. |
| `claude-code-skills/*/SKILL.md` | Any of the skill instructions. The shipped versions reflect one researcher's conventions. |
| `research-digest/frontend/` | UI, branding (titles, headers, footer). The shipped copy is generic. |

## What NOT to customize without thinking carefully

- **The Pipeline Contract** in [`ARCHITECTURE.md`](../ARCHITECTURE.md). Each rule exists because a past violation cost money. Read the rationale before relaxing one.
- **The 4-tier reading protocol.** Each tier has a cost reason. Skipping straight to tier 4 (a full paper in the main session) burns context and money.
- **The QMD patches.** The OpenRouter transport patch makes embedding **fail loudly** when the API is unreachable. Reverting it means a silent fallback to QMD's local model, which gives the wrong vectors for your vault. The `store.ts` patch keeps a re-embed from crashing, a dimension mismatch from wiping the vector table, and a re-created file from aborting `qmd update`.
- **Zero tools for scheduled LLM steps.** `integrate-paper.sh`, `enrich-llm.py`, cluster labelling and the digest's scoring run `claude -p` with no tools and return JSON that a script validates and writes. Don't give them file-write access or a shell: they read untrusted paper text, and a wrong write lands in the wrong paper without telling you. See [`unattended-claude.md`](unattended-claude.md).
- **The full-text ladder** (`fulltext_tier.py`). Text only moves up; scripts that replace a body check it first.

## Customization checklist (for a fresh adoption)

Before your first real run:

- [ ] Env file filled in (`VAULT_DIR`, `SOURCE_DIR`, `NAV_DIR`, `OPENROUTER_API_KEY`) and the Claude CLI logged in
- [ ] Vault registered as a QMD collection (default name `science`)
- [ ] `scientific-identity.md` written (and gitignored)
- [ ] (Digest) `topics.json` replaced with your own topics, then checked with `node scripts/poll-journals.js` (dry run)
- [ ] (Digest) `journals-config.json` and `grants-config.json` reflect your field
- [ ] (Digest) The three `prompts/*.txt` files tuned
- [ ] (Digest) `seed-pmids.json` populated and `build-profile.js` run once
- [ ] (Digest) Supabase project created, `research-digest/pipeline/schema.sql` applied
- [ ] (Digest) Vercel deploy of `research-digest/frontend/`, env vars set, Supabase placeholders replaced in browser JS
- [ ] Cron entries enabled for the schedules you want, after reading [`unattended-claude.md`](unattended-claude.md)

After the first week of real runs:

- [ ] Read the vault librarian's first health report and start your fix log
- [ ] Check `bin/digest-qc.sh` reports Healthy, and adjust `DIGEST_SCORING_ABORT_THRESHOLD_PCT` if 50% is too loose for your error rate
- [ ] Check whether the topic clusters make sense; if a cluster's total/core ratio is 3 or more, lower `SOFT_PERCENTILE`; if the clusters are too coarse, raise `LEIDEN_RESOLUTION`
