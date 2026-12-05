#!/usr/bin/env bash
# interest-drift.sh: monthly interest-drift detector for the research digest.
#
# Schedule it EVERY week, a few hours after the weekly run. The script itself
# decides whether this month still needs a run (data/drift-runs.json) and
# whether today's weekly run has finished, so a missed month is caught up the
# next week. Writes topic_suggestions rows in Supabase and nothing else;
# failures raise an alert through DIGEST_ALERT_CMD (scripts/notify.js).
#
# Needs, besides the weekly run's environment: a date-added sidecar for your
# vault (DIGEST_ADDED_DATES, or NAV_DIR / VAULT_DIR; see the header of
# scripts/interest-drift.js for the format) and the topic_suggestions table.
#
# Example crontab line (Sunday 09:00, after a 04:00 run):
#   0 9 * * 0 /path/to/research-digest/pipeline/bin/interest-drift.sh >> "$HOME/.local/state/research-digest/interest-drift.log" 2>&1
#
# Manual: bin/interest-drift.sh --dry-run      (writes nothing anywhere)

set -uo pipefail

PIPELINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${DIGEST_ENV_FILE:-$HOME/.config/ai-literature-os.env}"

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
export CLAUDE_BIN="${CLAUDE_BIN:-$(command -v claude || echo claude)}"
export TOPIC_SUGGESTIONS_ENV="${TOPIC_SUGGESTIONS_ENV:-production}"

echo "=== Interest drift started: $(date) ($*) ==="
EC=0
"$NODE" "$PIPELINE_DIR/scripts/interest-drift.js" "$@" || EC=$?
echo "  interest-drift.js exit code: $EC"
echo "=== Interest drift finished: $(date) ==="
exit "$EC"
