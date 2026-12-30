# `cron/`

Example crontab covering all scheduled jobs in the system. Copy what you want into your own crontab; ignore what you don't.

```
cron/
└── example-crontab    # All schedules, with comments; uncomment what you want
```

## Schedule overview

| Schedule | Job |
|---|---|
| Daily midnight | Vault pipeline (`sync-vault.sh`): convert → dedup → enrich → dedup again → upgrade stubs and preprints → retry preprint JATS → integrate → re-embed → relate → cluster → re-index |
| Daily 1 AM | Optional: other-collection re-embed through `qmd-openrouter.sh` (must run *after* vault sync; see Pipeline Contract item 5 in [`ARCHITECTURE.md`](../ARCHITECTURE.md)) |
| Monthly, 1st, 3:30 AM | Optional: date-added sidecar repair (`added-dates-backfill.py`) |
| Tue/Fri 4 AM | Vault librarian (`claude-code-agents/run-vault-librarian.sh`): health check |
| Sunday 4 AM | Optional: research digest weekly run (`research-digest/pipeline/bin/research-digest.sh`): apply accepted topics → poll and score papers → poll and score grants → prune old runs |
| Sunday 9 AM | Optional: Living Interests drift check (`bin/interest-drift.sh`); scheduled weekly, runs once a month |
| Sunday 9:15 AM | Optional: digest QC (`bin/digest-qc.sh`): did the run land in Supabase |

## Critical ordering

Any other-collection re-embed cron **must** run *after* the vault re-embed cron. The pinned QMD version silently ignores the `--collection` flag of `embed` (fixed upstream in May 2026, [tobi/qmd#558](https://github.com/tobi/qmd/issues/558)); ordering is the only enforcement. The digest's drift check and QC must run after the weekly digest run has finished.

If your timezone or run-frequency preferences differ, edit accordingly, but keep the ordering.

## QMD rules for scheduled jobs

- **Always through the wrapper.** Every `update` and `embed` goes through `vault-pipeline/scripts/qmd-openrouter.sh`. A bare `qmd embed` uses QMD's small local model; the patched `store.ts` then refuses to mix vector dimensions (a loud error), and an unpatched QMD silently drops your whole vector table.
- **`update && embed`, grouped.** Run `( … update && … embed ) >> log 2>&1`. Redirecting only `embed` hides a failing `update`, which runs first, and the log file may never appear.
- **Never force a re-embed from cron.** `embed -f` / `--force` is global across collections and re-bills the entire index. Do it by hand, deliberately, when you change embedding models.

## Claude CLI under cron

Read [`docs/unattended-claude.md`](../docs/unattended-claude.md) before adding a scheduled `claude -p` job of your own.

The vault-pipeline scripts that call `claude -p` (`enrich-llm.py`, `integrate-paper.sh`, `cluster-vault-graph.py`) and the librarian wrapper resolve the binary themselves: `$CLAUDE_BIN`, then `PATH`, then the newest nvm Node install, then `~/.local/bin`. They disable the CLI's self-updater for their own calls and retry once if the binary vanishes mid-run. The pipeline steps run with zero tools; a missing binary produces a `FATAL:` or `ERROR` log line, and the rest of the nightly chain still runs. `sync-vault.sh` exits 1 when any step failed. With the output redirected to a file, cron does not tell you about that by itself; append `|| your-alert-command` to the crontab line if you want to know the same night.

The librarian wrapper also raises `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` (`claude -p` otherwise stops background tasks after 10 minutes, about how long a librarian run takes), writes its own log, and writes a status file under `~/.local/state/ai-literature-os/cron-health/` that a separate monitor can watch.

The digest wrappers (`research-digest.sh`, `interest-drift.sh`) resolve `claude` in the same order, set `DISABLE_AUTOUPDATER=1`, and stop with a `FATAL:` line if it is not found. They do not retry a vanished binary; the weekly run's failed scoring batches go to its retry queue for the next run. They use `$NODE_BIN` or `node` on `PATH`; cron's `PATH` is minimal, so set `NODE_BIN` in the env file.
