#!/usr/bin/env bash
#
# run-vault-librarian.sh: cron wrapper for the vault librarian (suggested: Tue/Fri 04:00).
#
#   1. Resolves the `claude` binary robustly and disables the CLI's self-update for this run.
#   2. Runs vault-health-collect.sh, which does every shell check and writes a facts file.
#   3. Runs the librarian with NO shell: Pattern R from docs/unattended-claude.md. The session can
#      read the facts file, the vault, the nav dir and the report dir, write only in the report
#      dir, and has no Bash, no web, no subagents and no MCP servers.
#   4. Verifies a NEW dated report appeared, logs cost and permission denials, and writes a status
#      file an independent watchdog can read. Exits non-zero on any failure.
#
# Why each piece exists (all learned the hard way on a live install):
#   - A bare `claude` in cron died "command not found" for three runs while the CLI auto-updater
#     had the binary briefly missing. Nothing alerted, because the librarian IS the watchdog.
#   - The first version checked an undated report file the agent never wrote, so every run looked
#     failed. Success now means a dated vault-health-report-*.md newer than the run start.
#   - `claude -p` stops waiting for background tasks after CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS
#     (default 600000 on the version we measured). Runs took 549 to 674 s and one was killed 39 s
#     short of writing its report. This wrapper raises the ceiling to 30 minutes.
#   - The log lives outside /tmp: a reboot wiped the run-duration history and the log that the
#     self-detection check (7a) reads.
#   - The model reads paper metadata, tags and log lines, which are outside text. It should not
#     also hold a shell. The collector runs the commands; the model only reads and writes a report.
#
# Usage:  run-vault-librarian.sh            (from cron, see cron/example-crontab)
#
# Environment: everything vault-health-collect.sh reads, plus optionally
#   CLAUDE_BIN        preferred claude binary (falls back to PATH, newest nvm, ~/.local/bin)
#   LIBRARIAN_MODEL   default: sonnet
#   FIX_LOG           your fix ledger (default: "$REPORT_DIR/Pipeline Fix Log.md")
#
# Re-check the CLI flags below against your installed Claude Code version (docs/unattended-claude.md).

set -euo pipefail

# Allow running from inside another Claude Code session (nested runs refuse otherwise).
unset CLAUDECODE 2>/dev/null || true

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export REPO="${REPO:-$(cd "$SCRIPT_DIR/.." && pwd)}"
ENV_FILE="${ENV_FILE:-$HOME/.config/ai-literature-os.env}"
if [ -f "$ENV_FILE" ]; then set -a; source "$ENV_FILE"; set +a; fi
: "${VAULT_DIR:?VAULT_DIR not set; configure in $ENV_FILE}"
: "${NAV_DIR:?NAV_DIR not set; configure in $ENV_FILE}"

export REPORT_DIR="${REPORT_DIR:-$NAV_DIR/health-reports}"
export FIX_LOG="${FIX_LOG:-$REPORT_DIR/Pipeline Fix Log.md}"
export LIBRARIAN_STATE_DIR="${LIBRARIAN_STATE_DIR:-$HOME/.local/state/ai-literature-os}"
export LIBRARIAN_LOG="${LIBRARIAN_LOG:-$LIBRARIAN_STATE_DIR/vault-librarian.log}"
export LIBRARIAN_STAGED_DIR="${LIBRARIAN_STAGED_DIR:-$LIBRARIAN_STATE_DIR/staged}"
CRONHEALTH_DIR="${CRONHEALTH_DIR:-$LIBRARIAN_STATE_DIR/cron-health}"
STAGED="$LIBRARIAN_STAGED_DIR"
FACTS="$STAGED/librarian-facts.md"
LOGFILE="$LIBRARIAN_LOG"
mkdir -p "$REPORT_DIR" "$STAGED" "$CRONHEALTH_DIR"

# Cron jobs must never trigger the CLI's self-update: an update that replaces the binary while a
# job is mid-run makes later calls fail with "No such file or directory".
export DISABLE_AUTOUPDATER=1

# resolve_claude: print a usable claude path, or return 1. A stale CLAUDE_BIN pin (for example an
# nvm version directory that a `nvm install` replaced) falls through to the other locations.
# Same order as vault-pipeline/scripts/resolve-claude.sh: $CLAUDE_BIN, PATH, newest nvm, ~/.local/bin.
resolve_claude() {
    local c d
    if [ -n "${CLAUDE_BIN:-}" ] && [ -x "$CLAUDE_BIN" ]; then printf '%s\n' "$CLAUDE_BIN"; return 0; fi
    c="$(command -v claude 2>/dev/null || true)"
    if [ -n "$c" ] && [ -x "$c" ]; then printf '%s\n' "$c"; return 0; fi
    for d in $(ls -d "$HOME"/.nvm/versions/node/*/bin 2>/dev/null | sort -V -r || true); do
        if [ -x "$d/claude" ]; then printf '%s\n' "$d/claude"; return 0; fi
    done
    if [ -x "$HOME/.local/bin/claude" ]; then printf '%s\n' "$HOME/.local/bin/claude"; return 0; fi
    return 1
}

# write_status STATUS DETAIL: one-line JSON for a watchdog that does not depend on claude.
write_status() {
    local f="$CRONHEALTH_DIR/vault-librarian.json" safe
    safe="$(printf '%s' "$2" | tr -d '"\\' | tr '\n\r\t' '   ')"
    printf '{"job":"vault-librarian","ts":"%s","status":"%s","detail":"%s"}\n' \
        "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$1" "$safe" > "$f.tmp.$$" && mv -f "$f.tmp.$$" "$f"
}

# Newest dated report's mtime (epoch seconds), or 0. Success == a newer one appears.
newest_report_epoch() {
    python3 - "$REPORT_DIR" <<'PY'
import pathlib, sys
times = [p.stat().st_mtime for p in pathlib.Path(sys.argv[1]).glob("vault-health-report-*.md")]
print(int(max(times)) if times else 0)
PY
}

finish() {  # STATUS DETAIL EXIT_CODE
    write_status "$1" "$2"
    echo "$1: $2" >> "$LOGFILE"
    echo "=== Vault Librarian Finished: $(date '+%Y-%m-%d %H:%M:%S') ===" >> "$LOGFILE"
    exit "$3"
}

echo "=== Vault Librarian Started: $(date '+%Y-%m-%d %H:%M:%S') ===" >> "$LOGFILE"

if ! CLAUDE_BIN="$(resolve_claude)"; then
    echo "FATAL: claude binary not found" >&2
    finish fail "claude binary not found" 1
fi

BEFORE=$(newest_report_epoch)

# 1. Every shell check, before any model runs.
if ! COLLECT_WRAPPER_PID=$$ "$SCRIPT_DIR/vault-health-collect.sh" >> "$LOGFILE" 2>&1; then
    finish fail "collector failed; no model run" 1
fi
FAILED_CHECKS=$(grep -c '^CHECK FAILED' "$FACTS" || true)

# 2. The session's only rule source. --restricted ignores user, project and local settings, so this
#    file is the whole policy. Rules are generated with absolute paths: in permission rules a
#    leading "//" marks an absolute path (a single "/" was relative to the working directory on
#    the version we tested). File writes are governed by Edit(...) rules; on that version
#    Write(...) rules were reported as unmatched. Re-check both against your version.
SETTINGS="$STAGED/librarian-settings.json"
python3 - "$SETTINGS" "$VAULT_DIR" "$NAV_DIR" "$REPORT_DIR" "$(dirname "$FIX_LOG")" "$STAGED" <<'PY'
import json, sys
out, vault, nav, reports, fixlog_dir, staged = sys.argv[1:]
absolute = lambda p: "/" + p.rstrip("/") + "/**"
reads = sorted({vault, nav, reports, fixlog_dir, staged})
json.dump({"permissions": {
    "allow": [f"Read({absolute(p)})" for p in reads] + [f"Edit({absolute(reports)})", "Grep", "Glob"],
    "deny": ["Bash", "Agent", "WebFetch", "WebSearch"],
}}, open(out, "w"), indent=2)
PY

# 3. --restricted does not load agent files from .claude/agents, so pass the agent with --agents.
#    The tool list is overridden here: the interactive agent keeps Bash, this run does not.
AGENTS="$STAGED/librarian-agents.json"
python3 - "$SCRIPT_DIR/vault-librarian.md" "$AGENTS" <<'PY'
import json, re, sys
text = open(sys.argv[1], encoding="utf-8").read()
m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
fields = dict(line.split(": ", 1) for line in m.group(1).split("\n") if ": " in line)
json.dump({fields["name"]: {
    "description": fields["description"],
    "prompt": m.group(2),
    "tools": ["Read", "Glob", "Grep", "Write", "Edit"],
    "model": fields.get("model", "sonnet"),
}}, open(sys.argv[2], "w"))
PY

EMPTY_MCP="$STAGED/empty-mcp.json"
echo '{"mcpServers":{}}' > "$EMPTY_MCP"

TODAY="$(date +%F)"
PROMPT="Unattended run. Your facts file is $FACTS. Read it first and follow your instructions for the unattended run. Write the report to $REPORT_DIR/vault-health-report-$TODAY.md."
OUTPUT="$STAGED/librarian-output.json"

run_librarian() {
    cd "$LIBRARIAN_STATE_DIR"
    # claude-p-lint: pattern-r
    CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=1800000 \
    "$CLAUDE_BIN" -p "$PROMPT" \
        --restricted \
        --add-dir "$VAULT_DIR" --add-dir "$NAV_DIR" --add-dir "$REPORT_DIR" --add-dir "$(dirname "$FIX_LOG")" \
        --settings "$SETTINGS" \
        --tools "Read,Glob,Grep,Write,Edit" \
        --mcp-config "$EMPTY_MCP" --strict-mcp-config \
        --permission-mode default --permission-prompts none \
        --agents "$AGENTS" --agent vault-librarian \
        --model "${LIBRARIAN_MODEL:-sonnet}" \
        --output-format json \
        < /dev/null > "$OUTPUT" 2>> "$LOGFILE"
}

# stderr always goes to the log, never /dev/null: a headless claude with stderr discarded can fail
# with no trace at all.
RC=0
run_librarian || RC=$?
if [ "$RC" -ne 0 ] && [ ! -x "$CLAUDE_BIN" ]; then
    # The binary vanished mid-run (an updater elsewhere on the machine replaced it). Re-resolve once.
    echo "WARNING: claude binary missing after a failed run; re-resolving and retrying once" >> "$LOGFILE"
    sleep 10
    if CLAUDE_BIN="$(resolve_claude)"; then RC=0; run_librarian || RC=$?; fi
fi

# 4. Cost, turns and denials. An empty denial list is necessary, not sufficient: a check the model
#    skipped leaves no denial behind.
python3 - "$OUTPUT" >> "$LOGFILE" 2>&1 <<'PY' || true
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception as e:
    print(f"librarian: could not parse claude output: {e}")
    sys.exit()
den = d.get("permission_denials") or []
print(f"librarian: cost_usd={d.get('total_cost_usd')} turns={d.get('num_turns')} "
      f"is_error={d.get('is_error')} permission_denials={len(den)}")
for x in den:
    print("librarian: PERMISSION DENIAL", json.dumps(x)[:300])
PY

AFTER=$(newest_report_epoch)
if [ "$AFTER" -le "$BEFORE" ]; then
    finish fail "claude exit $RC; no new dated report in $REPORT_DIR" 1
elif [ "$FAILED_CHECKS" -gt 0 ]; then
    finish fail "wrote a fresh dated report; $FAILED_CHECKS collector check(s) failed" 1
fi
finish ok "wrote a fresh dated report" 0
