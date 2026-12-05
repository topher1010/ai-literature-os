#!/usr/bin/env bash
# digest-qc.sh: weekly research digest QC, a few hours after the weekly run.
#
# Runs scripts/digest-qc.js, prints its report, and on Warning or Broken (or a
# failed check) raises an alert through DIGEST_ALERT_CMD: an executable that
# receives a name and a description as two arguments (see scripts/notify.js).
# Without DIGEST_ALERT_CMD the report only goes to stdout, i.e. the cron log.
#
# Example crontab line (Sunday 09:15, after a 04:00 run):
#   15 9 * * 0 /path/to/research-digest/pipeline/bin/digest-qc.sh >> "$HOME/.local/state/research-digest/digest-qc.log" 2>&1
#
# Manual: bin/digest-qc.sh --no-write-state   (prints only; no state, no alert)

set -uo pipefail

PIPELINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${DIGEST_ENV_FILE:-$HOME/.config/ai-literature-os.env}"
DRY=0
[ "${1:-}" = "--no-write-state" ] && DRY=1

alert() {  # NAME DESCRIPTION
    if [ -n "${DIGEST_ALERT_CMD:-}" ]; then
        "$DIGEST_ALERT_CMD" "$1" "$2" || echo "  could not deliver alert: $1" >&2
    fi
}

if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
else
    echo "ERROR: missing $ENV_FILE (set DIGEST_ENV_FILE)" >&2
    [ "$DRY" -eq 0 ] && alert "Digest QC - check failed" "$ENV_FILE missing"
    exit 1
fi

NODE="${NODE_BIN:-$(command -v node || true)}"
if [ -z "$NODE" ]; then
    echo "FATAL: node not found; set NODE_BIN or PATH in the crontab" >&2
    [ "$DRY" -eq 0 ] && alert "Digest QC - check failed" "node binary not found"
    exit 1
fi

echo "=== Digest QC started: $(date) ==="
EC=0
REPORT="$("$NODE" "$PIPELINE_DIR/scripts/digest-qc.js" "$@")" || EC=$?
printf '%s\n  digest-qc.js exit code: %s\n' "$REPORT" "$EC"

if [ "$DRY" -eq 0 ]; then
    case "$EC" in
        0) ;;
        1|2) alert "Digest QC - research digest needs attention" \
               "$(printf '%s\n\nTriage: research-digest/pipeline/README.md, Triage after a run.' "$REPORT")" ;;
        *) alert "Digest QC - check failed" "digest-qc.js exit $EC" ;;
    esac
fi

echo "=== Digest QC finished: $(date) ==="
exit "$EC"
