# `claude-code-agents/`

```
claude-code-agents/
├── vault-librarian.md        # The health-check agent (interactive and unattended modes)
├── run-vault-librarian.sh    # Cron wrapper: resolve claude, collect facts, run with no shell, verify
└── vault-health-collect.sh   # Runs every shell check before the model starts; writes a facts file
```

> **Agent-agnostic note.** `vault-librarian.md` is Claude Code's agent format. The *operation*, a scheduled audit of paper counts, hash churn, integration backlog, cluster quality and digest run reports, is general and could be run by any agent runtime against the same vault and nav layer. The collector and the wrapper's checks are plain shell.

## What the librarian does

Audits pipeline health and writes a dated report, `vault-health-report-YYYY-MM-DD.md`, to `$REPORT_DIR`. Sections:

1. Pipeline execution: did last night's `sync-vault.sh` finish
2. Paper counts and integration backlog
3. Metadata quality: missing PMIDs, abstract-only rate, `enrichment_status: failed` split into stuck fields and real failures, false full text, sidecar coverage
4. Topic clusters: core size, total size and their ratio, with HETEROGENEOUS / DIFFUSE / REDUNDANT / MISLABELED observations
5. QMD index: orphan candidates (path-normalized), vec0 parity, per-hash sequence gaps, a live `vsearch` probe, hash churn, rate limits in the most recent run only
6. Cron jobs, with a self-detection check so the cron run never reports itself as a rival process
7. Research digest run reports (optional)
8. Maintenance watchlist: PaperQA2 index cruft measured per paper (never a day count), duplicate auto-resolve safety

It detects and reports. It never edits papers, caches, scripts or its own fix log.

## Two modes

**Interactive.** Copy `vault-librarian.md` to `~/.claude/agents/` and ask for a health check in a Claude Code session. The agent runs the shell command under each check itself.

**Unattended (cron).** `run-vault-librarian.sh` does this, in order:

1. Sources `$ENV_FILE` (default `~/.config/ai-literature-os.env`), sets `DISABLE_AUTOUPDATER=1`, and resolves the `claude` binary (`$CLAUDE_BIN`, then `PATH`, then the newest nvm version, then `~/.local/bin`), failing loudly if none is found.
2. Runs `vault-health-collect.sh`, which performs every check in the agent and writes `librarian-facts.md`, one `## <check>` section per check. A check that cannot run is written as `CHECK FAILED`, never as an empty result.
3. Runs the agent with **no shell, no web, no subagents and no MCP servers**. The session can read the facts file, the vault, the nav dir and the report dir, and can write only in the report dir. This is Pattern R in [`docs/unattended-claude.md`](../docs/unattended-claude.md); the wrapper generates the settings file and passes the agent with `--agents`, because restricted mode does not load agent files.
4. Logs cost, turns and any permission denials; checks that a **new dated report** appeared; writes a status file; exits non-zero on any failure, including a fresh report with failed collector checks.

Why the unattended run has no shell: the model reads paper metadata, tags and log lines, all derived from outside text. A session that reads untrusted text should not also hold a tool that runs commands. The collector does the deterministic work and the model only reads and writes.

**A new check goes in both files**: a section in `vault-librarian.md` (with its shell command and an **Unattended:** line naming the facts section) and a `check_*` function in `vault-health-collect.sh`.

## Installation

```bash
cp claude-code-agents/vault-librarian.md ~/.claude/agents/    # interactive mode
chmod +x claude-code-agents/*.sh
```

Crontab (Tue/Fri 04:00, after the nightly sync; see [`cron/example-crontab`](../cron/example-crontab)):

```cron
0 4 * * 2,5 $REPO/claude-code-agents/run-vault-librarian.sh
```

The wrapper writes its own log, so no redirect is needed. It reads the agent definition from this folder, not from `~/.claude/agents/`, so the cron run always matches the repository copy.

Before relying on it, read [`docs/unattended-claude.md`](../docs/unattended-claude.md) and probe what the session actually holds on your Claude Code version.

## Configuration

Set in your env file. Only `VAULT_DIR` and `NAV_DIR` are required.

| Variable | Default | Purpose |
|---|---|---|
| `REPORT_DIR` | `$NAV_DIR/health-reports` | Where dated reports go. Keep it outside `VAULT_DIR` so reports are not embedded. |
| `FIX_LOG` | `$REPORT_DIR/Pipeline Fix Log.md` | Your fix ledger (see below). |
| `LIBRARIAN_STATE_DIR` | `~/.local/state/ai-literature-os` | Log, staged facts, generated settings, status file. Not `/tmp`: a reboot there wipes the run history. |
| `CLAUDE_BIN` | resolved | Preferred binary; a stale pin falls through to the other locations. |
| `LIBRARIAN_MODEL` | `sonnet` | Model for the unattended run. |
| `QMD_COLLECTION`, `QMD_INDEX` | `science`, `~/.cache/qmd/index.sqlite` | Which QMD collection and index to audit. |
| `LIBRARIAN_VSEARCH_QUERY` | `test query for vault` | The one fixed `vsearch` probe (one embedding call per run). |
| `PQA_BASELINE_KB_PER_PAPER` | unset | PaperQA2 index KB per paper measured right after your last `--rebuild`. |
| `OTHER_EMBED_LOG` | unset | Log of a second QMD collection's embed cron, if you have one. |
| `DIGEST_RUNS_DIR` | `$REPO/research-digest/pipeline/runs` | Research digest run reports; skipped if absent. |

Assumes Linux with GNU coreutils, findutils, grep and sed, plus `python3` and `sqlite3`.

## Watching the watchdog

The librarian is the thing that watches your cron jobs, so when `claude` itself breaks, the librarian dies with everything it watches. The wrapper turns that into a loud failure (non-zero exit, a `FATAL` or `fail` line in the log) and writes a one-line status file:

```
$LIBRARIAN_STATE_DIR/cron-health/vault-librarian.json
{"job":"vault-librarian","ts":"...","status":"ok|fail","detail":"..."}
```

Point something that does **not** depend on Claude Code at that file and at the report directory: an alert when no new report appears by 05:00 on a librarian day, or when `status` is `fail`. Cron mail on a non-zero exit is the minimum.

## The fix log

The agent's first step is to read `$FIX_LOG`, an append-only ledger you keep. Without it, the librarian re-flags the same investigated issue every run and you re-investigate it. With it, each issue in the report is tagged `[NEW]`, `[RE-FLAG: see fix log YYYY-MM-DD]` or `[KNOWN COSMETIC]`. A workable entry format:

```markdown
## YYYY-MM-DD: short issue name

**Librarian claim** (report date, section): one-line restatement.
**Investigation**: what was checked and what was actually found.
**Action**: what was done, or "no action: false positive".
**Re-flagging expectation**: will it come back, and what should the librarian say next time?
```

Write an entry after re-reading the changed code, not after deciding on a change: an entry that claims a fix that never landed suppresses a real signal.

## How sanitization was done

The shipped files use environment variables for every path and contain no research-specific cluster names; examples are generic. The incidents cited in the agent's notes (a phantom sidecar gap, a mega-cluster false alarm, a self-reported rival process, a day-counter maintenance alarm) are from a real install and are kept because they explain why each check is written the way it is.
