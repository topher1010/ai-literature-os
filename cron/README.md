# `cron/`

Example crontab covering all scheduled jobs in the system. Copy what you want into your own crontab; ignore what you don't.

```
cron/
└── example-crontab    # All schedules, with comments — uncomment what you want
```

## Schedule overview

| Schedule | Job |
|---|---|
| Daily midnight | Vault pipeline (`sync-vault.sh`): convert → dedup → enrich → dedup again → upgrade stubs and preprints → retry preprint JATS → integrate → re-embed → relate → cluster → re-index |
| Daily 1 AM | Other-collection re-embed through `qmd-openrouter.sh` (must run *after* vault sync; see Pipeline Contract item 5 in [`ARCHITECTURE.md`](../ARCHITECTURE.md)) |
| Monthly, 1st, 3:30 AM | Optional: date-added sidecar repair (`added-dates-backfill.py`) |
| Tue/Fri 4 AM | Vault librarian: health check |
| Sunday 4 AM | Research digest: poll → score → store |

## Critical ordering

Any other-collection re-embed cron **must** run *after* the vault re-embed cron. The QMD `--collection` flag is silently ignored upstream ([tobi/qmd#558](https://github.com/tobi/qmd/issues/558)); ordering is the only enforcement.

If your timezone or run-frequency preferences differ, edit accordingly, but preserve the ordering invariant.

## QMD rules for scheduled jobs

- **Always through the wrapper.** Every `update` and `embed` goes through `vault-pipeline/scripts/qmd-openrouter.sh`. A bare `qmd embed` uses QMD's small local model; the patched `store.ts` then refuses to mix vector dimensions (a loud error), and an unpatched QMD silently drops your whole vector table.
- **`update && embed`, grouped.** Run `( … update && … embed ) >> log 2>&1`. Redirecting only `embed` hides a failing `update`, which runs first, and the log file may never appear.
- **Never force a re-embed from cron.** `embed -f` / `--force` is global across collections and re-bills the entire index. Do it by hand, deliberately, when you change embedding models.

## Claude CLI under cron

The vault-pipeline scripts that call `claude -p` (`enrich-llm.py`, `integrate-paper.sh`, `cluster-vault-graph.py`) resolve the binary themselves through `resolve-claude.sh` / `claude_cli.py`: `$CLAUDE_BIN`, then `PATH`, then the newest nvm Node install, then `~/.local/bin`. They disable the CLI's self-updater for their own calls, retry once if the binary vanishes mid-run, and run with zero tools. A missing binary produces a `FATAL:` or `ERROR` log line; the rest of the nightly chain still runs.

The librarian line calls `$CLAUDE_BIN` directly, so define `CLAUDE_BIN=` in the crontab. It also raises `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS`: `claude -p` otherwise terminates background tasks after 10 minutes, which is about how long a librarian run takes.
