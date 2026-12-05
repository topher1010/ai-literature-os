# Running `claude -p` unattended

This system runs Claude Code from cron: nightly paper tagging and cluster labelling, weekly digest scoring, and the Tue/Fri vault librarian. This page is for anyone building something similar. It covers how to give a scheduled session only the tools it needs, the flag behaviour that is easy to get wrong, how to keep a job from dying silently when the `claude` binary moves, and a lint that fails when a new job does not follow the rules.

The facts below were measured on one install and one Claude Code version. CLI flags and their behaviour change between releases. **Re-check every flag against the version you have installed** (`claude --help`, and the probe below) before you rely on it, and again after upgrades.

## Why a scheduled job needs a short tool list

A scheduled job reads text you did not write: abstracts, full text, preprint pages, web content, and log lines that quote them. Any of that text can contain instructions. Nobody is watching the session when it runs.

What bounds a session is the set of tools it holds, not what its prompt says. A sentence such as "do not fetch the web" or "treat this as data" is not a control: if the session holds a shell and network access, text that persuades it otherwise can use them. So the rule for unattended jobs is:

- A job that reads untrusted text and only needs to return an answer holds **no tools at all**.
- A job that must read files or search holds a **short allowlist**, confined to the directories it needs, with writes limited to its output location.
- No unattended session holds a shell, untrusted text and network access together.

A useful split that makes this easy: **scripts do the I/O, the model does the reasoning.** A script reads and stages the input, the model reasons over the staged file and returns JSON or writes one report, and a script validates and writes the result. Do not collapse the three into one session with broad tools.

Two further habits help: wrap untrusted text in clearly marked delimiters in the prompt and say it is data, and never splice model output into code. One of this project's scripts used to paste the model's JSON into a Python heredoc before parsing it; model output that contained `'''` could then execute code. Hand model output over through a file or stdin and parse it.

## The two patterns

Every unattended `claude -p` call uses one of two patterns.

### Pattern Z: zero tools

For any job whose prompt is "read this text, return JSON" (tagging, labelling, scoring, summarising).

```bash
"$CLAUDE_BIN" -p --model sonnet \
    --tools "" \
    --mcp-config /path/to/empty-mcp.json --strict-mcp-config \
    --permission-prompts none \
    --output-format json < prompt.txt > result.json 2>> job.log
```

with `empty-mcp.json` containing `{"mcpServers":{}}`.

- `--tools ""` removes the built-in tools.
- The empty MCP config with `--strict-mcp-config` is what keeps MCP servers out of the session. Do not count on `--tools ""` for that; confirm with the probe below that no server loads.
- `--permission-prompts none`: nothing waits for a human to approve anything.

### Pattern R: restricted allowlist

For a job that must read files or search, such as the vault librarian.

```bash
"$CLAUDE_BIN" -p "$PROMPT" \
    --restricted \
    --add-dir <each directory it may read> \
    --settings <generated settings file> \
    --tools "Read,Glob,Grep,Write,Edit" \
    --mcp-config <empty, or a config with only the servers it needs> --strict-mcp-config \
    --permission-mode default --permission-prompts none \
    [--agents <agents.json> --agent <name>] \
    --output-format json 2>> job.log
```

- `--restricted` ignores user, project and local settings, so the **generated settings file is the whole rule set**. Generate it in the wrapper on every run, with absolute paths, allowing reads only where the job needs them and edits only where it writes. Check whether your machine has a managed (system-wide) settings file; the reference install had none.
- `--restricted` does **not** load agent definitions from `.claude/agents/`. Pass the agent with `--agents` (a JSON object built from the agent's markdown) and select it with `--agent`. The `tools` list in that JSON is a second place to keep the list short.
- Avoid Bash. If a job truly needs it, list it explicitly and test it: under `--restricted` on the reference install, confinement to the allowed directories was proven for `Read` and for `cat` in Bash only. Probe every other command the job keeps before trusting it.

[`claude-code-agents/run-vault-librarian.sh`](../claude-code-agents/run-vault-librarian.sh) is a complete Pattern R wrapper. It runs all shell checks in a separate script first ([`vault-health-collect.sh`](../claude-code-agents/vault-health-collect.sh)), so the model session needs no shell at all.

## Flag behaviour that is easy to get wrong

Recorded on the reference install; re-check on yours.

- **`--allowedTools ""` is not a control.** `--allowedTools` only adds allow rules, so the empty form changes nothing: the session still holds every default tool. Several jobs on the reference install used it believing it removed tools. Use `--tools`.
- **A prompt instruction is not a control.** What counts is the tool list the CLI loads, intersected with the permission rules that apply.
- **`--restricted` changes where rules come from** (only `--settings`) **and drops agent files** (use `--agents`).
- **File-write rules.** On the version tested, the CLI reported `Write(path)` allow rules as unmatched: file-editing tools were governed by `Edit(path)` rules only. In those rules a path starting with `//` was absolute and a single `/` was relative to the working directory. Generate rules accordingly and confirm with a probe.
- **Background-task ceiling.** In print mode, `claude -p` waits for background tasks only up to `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` (600000 ms on the version measured) and then terminates. A librarian run that needed about 640 s was killed 39 s before writing its report. Set the variable on the call (the librarian wrapper uses 30 minutes rather than unlimited, so a wedged run still ends).
- **Nested sessions.** Launching `claude` from inside a Claude Code session is refused unless `CLAUDECODE` is unset; wrappers do `unset CLAUDECODE`.

## Probe what a session actually holds

Never trust a flag's name. One cheap call, run from the job's working directory with exactly the job's policy flags, prints the tools, MCP servers and agents the session was given:

```bash
cd <job working dir> && env -u CLAUDECODE DISABLE_AUTOUPDATER=1 \
  claude -p "Reply with exactly: OK" --model haiku --max-turns 1 \
  --output-format stream-json --verbose <the job's policy flags> < /dev/null \
  | grep '"subtype":"init"' | jq '{tools, mcp_servers, agents}'
```

For Pattern Z you want an empty tool list and no servers. For Pattern R you want exactly the listed tools. To test confinement, also run a probe that tries to read or write just outside the allowed directories and confirm it shows up as a permission denial.

## Resolving the `claude` binary

Cron jobs that call a bare `claude` fail in ways that are easy to miss:

- **Cron has almost no PATH.** A CLI installed as an npm global under nvm is invisible to it. Hardcoding `~/.nvm/versions/node/vXX/bin` breaks on the next `nvm install`.
- **The auto-updater can make the binary vanish.** While Claude Code updates itself, the `claude` path can be missing for a few seconds. On the reference install this killed four of ten calls in a nightly loop, and three librarian runs in a row died with `command not found`.
- **Another session can trigger it.** A long-running interactive session on the same machine kept reinstalling the CLI every 30 minutes; any scheduled call that landed in the few-second gap failed. Disabling updates in the cron jobs alone did not prevent that.

What works:

1. **Resolve at run start from several places**: `$CLAUDE_BIN` if set and executable, then `PATH`, then the newest nvm version directory that contains `claude`, then `~/.local/bin/claude`. Fail loudly (non-zero exit, a `FATAL` log line) if none exists.
2. **`export DISABLE_AUTOUPDATER=1`** in every scheduled job, so a job never starts an update itself.
3. **Re-resolve and retry once** when a call fails and the resolved path is no longer executable (in Python, on `FileNotFoundError`). Wait a few seconds first. A second miss raises, so the job never writes partial output on the strength of a missing binary.
4. If you keep a long-running interactive session on the same machine, start it with `DISABLE_AUTOUPDATER=1` too, or restart it after updates.

This repository's `vault-pipeline/scripts/resolve-claude.sh` (shell) and `claude_cli.py` (Python) implement 1 to 3 for the nightly pipeline; the librarian wrapper carries its own copy. The digest wrappers in `research-digest/pipeline/bin/` implement 1 and 2.

## Logging and knowing that it worked

- **Send stderr to a log file, never `/dev/null`.** Under `nohup` with stderr discarded, `claude -p` was observed to fail with no trace at all.
- **Detach with `setsid`, not `nohup`,** when a background job pipes a prompt into `claude -p` (`setsid bash -c '... >> job.log 2>&1' < /dev/null &`). Under `nohup` that pipe hung.
- **Use `--output-format json`** and log `total_cost_usd`, `num_turns`, `is_error` and `permission_denials` from the result. A denial means the session tried something its rules forbid; investigate it. An empty denial list is necessary, not sufficient: a step the model silently skipped leaves no denial behind.
- **Verify the artifact, not the exit code.** Success means the expected output exists and is new: for the librarian, a dated report file newer than the run start. The first version of that check looked for an undated file the agent never wrote, so every run, including successful ones, was logged as a failure until someone noticed.
- **Keep logs out of `/tmp`** if anything reads them later. A reboot wiped the run-duration history that later decided an investigation.
- **Write a status file and watch it from outside.** If the job that watches your pipeline is itself a `claude` job, it dies with everything else when `claude` breaks. A one-line JSON status file (`{"job","ts","status","detail"}`) plus an independent check (cron mail on non-zero exit, or another tool that alerts when no fresh report appears) turns a silent multi-day gap into a next-morning alert.
- **Distinguish "checked, nothing found" from "could not check".** The librarian's collector writes `CHECK FAILED` for a check that could not run and `no matches` for a clean one, and the wrapper marks the run failed if any check failed.

## A lint that keeps new jobs honest

Rules in a document drift. A lint makes them fail a build instead.

[`docs/examples/claude-p-lint.sh`](examples/claude-p-lint.sh) scans the trees you give it for `claude -p` call sites (shell `"$CLAUDE_BIN" -p`, Python argument lists, Node `execFileSync`/`spawn`) and requires a marker comment within five lines above each one:

```bash
# claude-p-lint: pattern-z            zero tools
# claude-p-lint: pattern-r            restricted allowlist, no Bash
# claude-p-lint: pattern-r bash       restricted allowlist that deliberately includes Bash
# claude-p-lint: exempt <reason>      not a scheduled job (say why)
```

It then checks that the call actually carries that pattern's flags. When the arguments come from a named array or constant (`"${ARGS[@]}"`, `...FLAGS`, `+ ZERO_TOOL_ARGS`), it finds that definition in the scanned files and checks it too; a name it cannot find is itself a finding, so a new way of building argv cannot slip past unchecked. It flags `--allowedTools` under Pattern Z explicitly.

```bash
docs/examples/claude-p-lint.sh --self-test                 # built-in good and bad fixtures
docs/examples/claude-p-lint.sh vault-pipeline/scripts research-digest/pipeline/scripts claude-code-agents
```

Exit 0 means clean, 1 means findings. Run it nightly (have the failure create an alert, not just a log line) or as a pre-commit or CI step. Detection is regular-expression based, not a parser: when you introduce a new call style, add a fixture for it.

## Checklist for a new scheduled job

1. Does it need any tool? If it only reads text and returns an answer, use Pattern Z.
2. If it needs files, use Pattern R with a generated settings file, explicit `--add-dir`, an explicit `--tools` list, and no Bash unless there is no alternative. Move shell work into a script that runs before the model.
3. Run the probe with the job's exact flags and read the tool list.
4. Resolve the binary robustly, export `DISABLE_AUTOUPDATER=1`, and retry once on a vanished binary.
5. Log stderr and the JSON result; verify the output artifact; write a status file someone else watches.
6. Add the `claude-p-lint` marker and run the lint.
7. After every Claude Code upgrade, re-run the probe for each pattern.
