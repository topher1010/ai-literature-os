# `claude-code-skills/`

Six [Claude Code skills](https://docs.claude.com/en/docs/claude-code/skills) that I happen to use. Five run in forked context to keep search results and verification chatter out of the main session; `/new-topic` runs in the main session because you review its numbers and decide.

> **Agent-agnostic note.** These specific files are Claude Code's skill format — slash commands, frontmatter, allowed-tools. The *operations* they wrap (vault search, deep synthesis, paper intake, adversarial review, claim verification) are general; another agent runtime would need its own equivalents but would do the same work against the same vault and nav layer.

```
claude-code-skills/
├── science-search/      # Fast vault + PubMed search (2-10 sec)
├── deep-synthesis/      # PaperQA2 vault-wide synthesis (30-60 sec)
├── add-papers/          # PMID/DOI/bioRxiv intake; updates QMD + PaperQA2 immediately
├── critique/            # Adversarial review of a draft: PMID and retraction check + 9 failure modes
├── consensus-check/     # Optional. Claim-defensibility check via Consensus.app MCP (vendor dep)
└── new-topic/           # Add, fade or retire a research-digest topic (search + prompt line), checked before applying
```

## Routing

- `/science-search` — to **find** papers
- `/deep-synthesis` — for **integrated answers** across many papers
- `/add-papers` — to **import** new ones (auto-indexed)
- `/critique` — to **stress-test a draft** for citation/synthesis problems before it ships
- `/consensus-check` — to **verify a specific claim** against the broader literature aggregate (Consensus.app, paid third-party)
- `/new-topic`: to **change what the weekly digest follows**: drafts the PubMed searches and the scoring-prompt line for a new interest, measures volume, anchor coverage and sample scores, and applies it only after you approve

The first three cross-reference each other and suggest the alternative when appropriate. `/critique` is read-only and returns a concerns list. `/consensus-check` is explicit-invocation-only.

## Public maturity

| Skill | Setup cost | External dependency | Maturity |
|---|---|---|---|
| `/science-search` | none beyond the vault pipeline | PubMed (free) | Drop-in if you use Claude Code. |
| `/deep-synthesis` | PaperQA2 index + OpenRouter | OpenRouter (paid) | Drop-in. Costs ~3¢/query against your own OpenRouter credit. |
| `/add-papers` | `add-paper.py` on PATH | PubMed + bioRxiv (free) | Drop-in. |
| `/critique` | none beyond the vault pipeline | PubMed (free) | Drop-in. |
| `/new-topic` | Research digest set up, with `config/topics.json` | PubMed (free) + a few Claude calls per check | Drop-in if you run the digest. Never edits `topics.json` itself; `topic-apply.js` does. |
| `/consensus-check` | Consensus.app account + MCP install + OAuth | Consensus.app (free tier = 30/month MCP queries; paid tiers exist) | Drop-in if you use Claude Code AND have a Consensus.app account. See [`docs/setup.md`](../docs/setup.md) → "Consensus.app integration." |

## PubMed access: `pubmed-helper.py`, no MCP

Every skill that touches PubMed calls `vault-pipeline/scripts/pubmed-helper.py`, a thin wrapper around the NCBI E-utilities REST API (`search`, `fetch`, `pmc-fetch`, `related`, `by-doi`). No PubMed MCP server is needed. A skill that names a tool from a server that is not connected fails silently (the call is simply never made), which is how a PMID-verification step can look like it ran when it did not. If you add your own skills, check every `mcp__<server>__*` name in them against the servers you actually have connected.

## Index updates after intake

`/add-papers` updates PaperQA2 and QMD right after intake. It always goes through `qmd-openrouter.sh`, never bare `qmd` (a bare embed uses a different, local model and trips the vector-dimension guard), and runs the chain without pipes so a failed step stops the chain. See the skill for the details.

## The `/critique` → `/consensus-check` pairing (optional)

A useful pattern when running `/critique` on a draft: three of `/critique`'s nine failure-mode tags are good candidates for a targeted `/consensus-check` follow-up by the user:

- `single_paper_synthesis` — does the broader literature corroborate the one-paper anchor?
- `single_source_contrarian` — does the field aggregate confirm or contradict the contrarian framing?
- `confidence_without_convergence` — is convergent evidence actually out there?

The other five `/critique` tags (`wrong_pmid`, `cross_domain_leap`, `exceeds_cited_evidence`, `coverage_gap`, `abstract_vs_fulltext`) are resolved internally by `/critique`'s own PubMed and vault checks — chaining to Consensus wastes quota.

The pairing is **opt-in**: `/critique` will not auto-recommend running `/consensus-check`, and `/consensus-check` is explicit-invocation-only in the shipped configuration. The user decides whether external corroboration is warranted, claim by claim. Cap at ~3 chained queries per `/critique` session.

## No writing skill is shipped here

This repo helps you find, organize, synthesize, and stress-test evidence; the writing is yours. If you want a writing-assist skill in your own private setup, build one — but consider [NIH AI policy](https://grants.nih.gov/) and your target journal's policy first.

## How sanitization was done

The shipped skills use `$VAULT_DIR` and `$NAV_DIR` env paths and reference scripts as `./vault-pipeline/scripts/…` not absolute paths. No researcher-specific content. `/consensus-check`'s quota state file path is `${CLAUDE_STATE_DIR:-~/.claude/state}/consensus-quota.json` — override via env var if your install uses a different state directory.

## Installation

After cloning:

```bash
for d in claude-code-skills/*/; do cp -r "$d" ~/.claude/skills/; done
```

For session context (who the agent is working with), copy `templates/scientific-identity-template.md` to `scientific-identity.md` somewhere your agent loads it. The filled-in version is gitignored.

For `/consensus-check` specifically, complete the one-time setup in [`docs/setup.md`](../docs/setup.md) → "Consensus.app integration" before first use.
