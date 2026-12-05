#!/usr/bin/env bash
#
# resolve-claude.sh: shared helpers for shell scripts that call `claude -p`.
# Source it; it only defines functions and variables.
#
#     source "$(dirname "${BASH_SOURCE[0]}")/resolve-claude.sh"
#     if ! CLAUDE_BIN="$(resolve_claude)"; then
#         echo "FATAL: claude binary not found" >&2
#         exit 1
#     fi
#     echo "$PROMPT" | "$CLAUDE_BIN" -p --model sonnet "${CLAUDE_ZERO_TOOL_ARGS[@]}"
#
# The Python twin is claude_cli.py, and the digest wrappers in
# research-digest/pipeline/bin carry a copy of resolve_claude; keep them in step.
#
# Why this exists:
#   - Cron has almost no PATH. A claude CLI installed as an npm global under nvm
#     is invisible to it, so a bare `claude` fails on every scheduled run.
#   - The binary can vanish for a few seconds while Claude Code updates itself
#     (any other Claude Code session on the machine can trigger that). Scheduled
#     jobs should never start an update themselves, so this file exports
#     DISABLE_AUTOUPDATER=1, and callers should re-resolve and retry once when
#     a call fails and "$CLAUDE_BIN" is no longer executable.
#   - Nightly LLM steps read untrusted paper text and only return JSON, so they
#     should hold zero tools. `--allowedTools ""` is NOT a control (it only adds
#     allow rules; the empty form changes nothing). `--tools ""` removes the
#     built-in tools, an empty `--mcp-config` with `--strict-mcp-config` removes
#     MCP servers, and `--permission-prompts none` makes anything that would
#     prompt fail closed. Requires a Claude Code CLI recent enough to have
#     those flags (check `claude --help`).

_RESOLVE_CLAUDE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

export DISABLE_AUTOUPDATER=1

# Pattern Z: zero tools, zero MCP servers, nobody answers permission prompts.
CLAUDE_ZERO_TOOL_ARGS=(
    --tools ""
    --mcp-config "$_RESOLVE_CLAUDE_DIR/empty-mcp.json"
    --strict-mcp-config
    --permission-prompts none
)

# resolve_claude: echo a usable `claude` binary path (exit 0), or return 1.
# Resolution order:
#   1. $CLAUDE_BIN, if set and executable.
#   2. PATH lookup.
#   3. Newest nvm node version that ships a claude binary (sort -V, descending),
#      so a later `nvm install` does not strand a hardcoded path.
#   4. ~/.local/bin/claude (native installer location).
resolve_claude() {
    local c d
    if [ -n "${CLAUDE_BIN:-}" ] && [ -x "$CLAUDE_BIN" ]; then
        printf '%s\n' "$CLAUDE_BIN"
        return 0
    fi
    c="$(command -v claude 2>/dev/null || true)"
    if [ -n "$c" ] && [ -x "$c" ]; then
        printf '%s\n' "$c"
        return 0
    fi
    for d in $(ls -d "$HOME"/.nvm/versions/node/*/bin 2>/dev/null | sort -V -r || true); do
        if [ -x "$d/claude" ]; then
            printf '%s\n' "$d/claude"
            return 0
        fi
    done
    if [ -x "$HOME/.local/bin/claude" ]; then
        printf '%s\n' "$HOME/.local/bin/claude"
        return 0
    fi
    return 1
}
