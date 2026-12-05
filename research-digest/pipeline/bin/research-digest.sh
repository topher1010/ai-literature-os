#!/usr/bin/env bash
# research-digest.sh: the weekly research digest run (cron, once a week).
#
#   0. Apply accepted topic suggestions to config/topics.json (Supabase only, no LLM)
#   1. Poll PubMed + bioRxiv for new papers, keyword-score, embed (no LLM)
#   2. Score + summarize papers with `claude -p` (zero tools), upsert to Supabase
#   3. Poll NIH Reporter for grants, embed (no LLM)
#   4. Score + summarize grants, upsert to Supabase
#   then prune run folders older than DIGEST_RETENTION_DAYS (default 56).
#
# Candidates that fail scoring or validation persist in data/retry-queue.json
# and are re-scored first on the next run. Each run writes its artifacts
# (embedded-*.json, pending-seen-*.json, topics.json snapshot, run-report.json)
# to runs/<timestamp>/. data/seen-*.json is committed only after the Supabase
# write succeeds, so a partial failure never silently skips candidates.
#
# Environment: sourced from DIGEST_ENV_FILE (default ~/.config/ai-literature-os.env).
# Needs SUPABASE_URL, SUPABASE_SERVICE_KEY, OPENROUTER_API_KEY. CLAUDE_BIN is
# optional: without it the wrapper looks on PATH, in the newest nvm install
# and in ~/.local/bin, and stops with a FATAL line if claude is not found.
#
# Example crontab line (Sunday 04:00, local time):
#   0 4 * * 0 /path/to/research-digest/pipeline/bin/research-digest.sh >> "$HOME/.local/state/research-digest/research-digest.log" 2>&1

set -uo pipefail

PIPELINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${DIGEST_ENV_FILE:-$HOME/.config/ai-literature-os.env}"
RETENTION_DAYS="${DIGEST_RETENTION_DAYS:-56}"

if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
else
    echo "ERROR: missing $ENV_FILE (set DIGEST_ENV_FILE)" >&2
    exit 1
fi

NODE="${NODE_BIN:-$(command -v node || true)}"
if [ -z "$NODE" ]; then
    echo "FATAL: node not found; set NODE_BIN or PATH in the crontab" >&2
    exit 1
fi
# Scheduled jobs never start a Claude Code self-update; the binary can vanish
# while one runs. Find claude the way vault-pipeline/scripts/resolve-claude.sh
# does (keep the two in step): $CLAUDE_BIN, PATH, the newest nvm install, then
# ~/.local/bin. Cron has a minimal PATH.
export DISABLE_AUTOUPDATER=1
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
if ! CLAUDE_BIN="$(resolve_claude)"; then
    echo "FATAL: claude binary not found; set CLAUDE_BIN or PATH in the crontab" >&2
    exit 1
fi
export CLAUDE_BIN

# Run-scoped artifact directory. All node scripts honor DIGEST_RUN_DIR.
RUN_DIR="$PIPELINE_DIR/runs/$(date +%Y%m%dT%H%M%S)"
mkdir -p "$RUN_DIR"
export DIGEST_RUN_DIR="$RUN_DIR"

echo "=== Research Digest started: $(date) (run dir: $RUN_DIR) ==="

# ── Step 0: apply accepted topic suggestions ──
# Reads topic_suggestions rows accepted on the digest page and applies them to
# config/topics.json under the topics lock (atomic rename), BEFORE
# poll-journals snapshots the file for this run. `timeout` bounds a hung
# request. Its exit code never stops the run: on any failure the run
# continues with the last validated topics.json.
# DIGEST_RUN_DIR is unset for this step on purpose. The pipeline modules
# snapshot topics.json into the run dir the first time they load it, and
# later steps reuse that snapshot. If this step created the snapshot, it
# would hold the file from BEFORE the apply, and the run would poll and
# score without the topic it had just added. (topic-check.js also loads its
# heavy modules lazily for the same reason.)
EC=0
echo "--- Step 0: applying accepted topic suggestions ---"
TOPIC_SUGGESTIONS_ENV="${TOPIC_SUGGESTIONS_ENV:-production}" \
    timeout 180 env -u DIGEST_RUN_DIR "$NODE" "$PIPELINE_DIR/scripts/topic-apply.js" --from-supabase || EC=$?
echo "  topic-apply.js exit code: $EC (never stops the run)"

# ── Step 1: poll journals (PubMed + bioRxiv fetch, keyword score, embed) ──
EC=0
echo "--- Step 1: polling journals ---"
"$NODE" "$PIPELINE_DIR/scripts/poll-journals.js" --commit --score || EC=$?
echo "  poll-journals.js exit code: $EC"

# ── Step 2: score + summarize papers ──
if [ -f "$RUN_DIR/embedded-papers.json" ]; then
    EC=0
    echo "--- Step 2: scoring papers ---"
    "$NODE" "$PIPELINE_DIR/scripts/score-with-claude.js" papers || EC=$?
    echo "  score-with-claude.js (papers) exit code: $EC"
else
    echo "--- Step 2: no embedded papers, skipping (queued retries wait for the next run with candidates) ---"
fi

# ── Step 3: poll grants (NIH Reporter fetch, embed) ──
EC=0
echo "--- Step 3: polling grants ---"
"$NODE" "$PIPELINE_DIR/scripts/poll-grants.js" --commit --score || EC=$?
echo "  poll-grants.js exit code: $EC"

# ── Step 4: score + summarize grants ──
if [ -f "$RUN_DIR/embedded-grants.json" ]; then
    EC=0
    echo "--- Step 4: scoring grants ---"
    "$NODE" "$PIPELINE_DIR/scripts/score-with-claude.js" grants || EC=$?
    echo "  score-with-claude.js (grants) exit code: $EC"
else
    echo "--- Step 4: no embedded grants, skipping ---"
fi

# ── Retention: prune run folders older than RETENTION_DAYS ──
find "$PIPELINE_DIR/runs" -mindepth 1 -maxdepth 1 -type d -mtime "+${RETENTION_DAYS}" -exec rm -rf {} + || true

echo "=== Research Digest finished: $(date) ==="
