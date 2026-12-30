#!/usr/bin/env bash
#
# vault-health-collect.sh: runs every shell check of the vault librarian BEFORE the model starts
# and writes the results to one staged markdown file, one "## <check>" section per check.
#
# Why this exists: the unattended librarian run (run-vault-librarian.sh) gives the model no shell.
# The model reads paper metadata, tags and log lines, all of which come from outside text, so it
# should not also hold a tool that can run commands. This script does the deterministic work; the
# model only reads the facts file and writes the report. See docs/unattended-claude.md.
#
# Every check here mirrors a numbered section of vault-librarian.md. A new check goes in BOTH files.
#
# Result handling: each check runs in its own function inside an `if`, so `set -e` does not fire,
# and each producer stage is captured on its own with its stderr, so a failed producer is never
# mistaken for an empty result. For `grep`, status 1 with empty stderr is a no-match and is
# healthy; status 2 or stderr text is a failure. For every other producer, any nonzero status or
# stderr text is a failure. A failed check is written as "CHECK FAILED: status <N>" with that
# stage's stderr, and collection continues. The wrapper counts CHECK FAILED lines.
#
# Usage (normally called by run-vault-librarian.sh, which exports the environment):
#   vault-health-collect.sh                  # writes $LIBRARIAN_STATE_DIR/staged/librarian-facts.md
#
# Environment (from $ENV_FILE, default ~/.config/ai-literature-os.env):
#   VAULT_DIR, NAV_DIR           required
#   REPORT_DIR                   where dated reports live (default: $NAV_DIR/health-reports)
#   LOG_DIR                      where sync-vault.sh logs
#                                (default: ${XDG_STATE_HOME:-~/.local/state}/ai-literature-os/logs)
#   QMD_COLLECTION               default: science
#   QMD_INDEX                    default: ~/.cache/qmd/index.sqlite
#   PQA_INDEX_DIR                default: $NAV_DIR/paperqa-index
#   PQA_BASELINE_KB_PER_PAPER    optional; record it after a PaperQA2 rebuild (see 9a)
#   OTHER_EMBED_LOG              optional; log of a second-collection embed cron
#   DIGEST_RUNS_DIR              optional; default $REPO/research-digest/pipeline/runs
#   LIBRARIAN_VSEARCH_QUERY      optional; the one fixed vsearch query (a neutral phrase)
#   LIBRARIAN_STATE_DIR          default: ~/.local/state/ai-literature-os
#
# Assumes GNU coreutils, findutils, grep and sed (Linux). On macOS install the GNU tools first.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${REPO:-$(cd "$SCRIPT_DIR/.." && pwd)}"
ENV_FILE="${ENV_FILE:-$HOME/.config/ai-literature-os.env}"
if [ -z "${VAULT_DIR:-}" ] && [ -f "$ENV_FILE" ]; then
    set -a; source "$ENV_FILE"; set +a
fi
: "${VAULT_DIR:?VAULT_DIR not set; configure in $ENV_FILE}"
: "${NAV_DIR:?NAV_DIR not set; configure in $ENV_FILE}"

SV="$VAULT_DIR"
NAV="$NAV_DIR"
HR="${REPORT_DIR:-$NAV_DIR/health-reports}"
COLLECTION="${QMD_COLLECTION:-science}"
INDEX="${QMD_INDEX:-$HOME/.cache/qmd/index.sqlite}"
SYNC_SRC="${LOG_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/ai-literature-os/logs}/sync-vault.log"
OTHER_SRC="${OTHER_EMBED_LOG:-}"
RUNS_DIR="${DIGEST_RUNS_DIR:-$REPO/research-digest/pipeline/runs}"
QMD_WRAPPER="${QMD_WRAPPER:-$REPO/vault-pipeline/scripts/qmd-openrouter.sh}"
PKL="${PQA_INDEX_DIR:-$NAV_DIR/paperqa-index}/docs.pkl"
VSEARCH_QUERY="${LIBRARIAN_VSEARCH_QUERY:-test query for vault}"
STATE_DIR="${LIBRARIAN_STATE_DIR:-$HOME/.local/state/ai-literature-os}"
LIBRARIAN_LOG="${LIBRARIAN_LOG:-$STATE_DIR/vault-librarian.log}"
STAGED="${LIBRARIAN_STAGED_DIR:-$STATE_DIR/staged}"
WRAPPER_PID="${COLLECT_WRAPPER_PID:-$PPID}"

FACTS="$STAGED/librarian-facts.md"
SYNC_LOG="$STAGED/sync-vault.log"
OTHER_LOG="$STAGED/other-embed.log"
TODAY="$(date +%F)"
ERRF="$(mktemp)"
trap 'rm -f "$ERRF"' EXIT

mkdir -p "$STAGED"
rm -f "$FACTS" "$SYNC_LOG" "$OTHER_LOG"

shopt -s nullglob
PAPERS=("$SV"/*.md)
TOPICS=("$NAV"/_topic-*.md)
shopt -u nullglob

# ── helpers ──────────────────────────────────────────────────────────────────

RESULT=""; FAILURE=""; FAILED_STATUS=0; OUT=""
emit() { RESULT+="$*"$'\n'; }

# stage <grep|other> <command...>: stdout into OUT; returns 1 and records the failure if it failed.
stage() {
    local kind="$1"; shift
    local rc=0 err
    : > "$ERRF"
    OUT=$("$@" 2>"$ERRF") || rc=$?
    err=$(cat "$ERRF")
    if [ "$rc" -eq 0 ] && [ -z "$err" ]; then return 0; fi
    if [ "$kind" = grep ] && [ "$rc" -eq 1 ] && [ -z "$err" ]; then return 0; fi
    FAILED_STATUS=$rc
    FAILURE="stage: $1"$'\n'"$err"
    return 1
}

# Pure transforms over a captured value. They have no no-match status of their own.
lines_in()   { if [ -z "$1" ]; then echo 0; else printf '%s\n' "$1" | wc -l | tr -d ' '; fi; }
not_system() { if [ -n "$1" ]; then printf '%s\n' "$1" | sed '\#/_[^/]*$#d'; fi; }
last_line()  { if [ -n "$1" ]; then printf '%s\n' "$1" | sed -n '$p'; fi; }
log_missing() { emit "LOG MISSING: $1 at $(date '+%F %T')"; }

# run_check <heading> <function>: writes one section, whatever the function does.
run_check() {
    local heading="$1" fn="$2" rc=0
    RESULT=""; FAILURE=""; FAILED_STATUS=0
    if "$fn"; then rc=0; else rc=$?; fi
    {
        echo "## $heading"
        if [ -n "$FAILURE" ]; then
            echo "status: $FAILED_STATUS"
            echo "CHECK FAILED: status $FAILED_STATUS"
            printf '%s\n' "$FAILURE"
            [ -z "$RESULT" ] || printf 'partial output:\n%s' "$RESULT"
        elif [ "$rc" -ne 0 ]; then
            echo "status: $rc"
            echo "CHECK FAILED: status $rc"
            [ -z "$RESULT" ] || printf 'partial output:\n%s' "$RESULT"
        else
            echo "status: 0"
            if [ -n "$RESULT" ]; then printf '%s' "$RESULT"; else echo "no matches"; fi
        fi
        echo
    } >> "$FACTS"
}

# The slice of an append-only log from the LAST line matching <marker-regex> to the end.
# Counting over the whole file mixes in errors from runs months ago.
SLICE=""
last_run_slice() {  # <log> <marker-regex>; sets SLICE (empty if the marker never appears)
    local start
    SLICE=""
    stage grep grep -nE "$2" "$1" || return 1
    start=$(last_line "$OUT"); start=${start%%:*}
    if [ -n "$start" ]; then
        stage other tail -n "+$start" "$1" || return 1
        SLICE=$OUT
    fi
}

# ── log copies (the session reads these copies, never the live logs) ────────

copy_log() {  # <source> <dest>: a missing source is reported by the sections that read it
    if [ -n "$1" ] && [ -f "$1" ]; then cp -p "$1" "$2"; fi
}
copy_log "$SYNC_SRC" "$SYNC_LOG"
copy_log "$OTHER_SRC" "$OTHER_LOG"

# ── checks (numbers follow vault-librarian.md) ───────────────────────────────

check_0() {
    emit "vault: $SV"
    emit "nav: $NAV"
    emit "report dir: $HR"
    emit "fix log: ${FIX_LOG:-$HR/Pipeline Fix Log.md}"
    emit "qmd collection: $COLLECTION"
    emit "staged sync log copy: $SYNC_LOG"
    if [ -n "$OTHER_SRC" ]; then emit "staged other-embed log copy: $OTHER_LOG"; fi
}

check_1() {
    if [ ! -f "$SYNC_LOG" ]; then log_missing "$SYNC_SRC"; return 0; fi
    stage other tail -5 "$SYNC_LOG" || return 1
    emit "$OUT"
}

check_2() {
    stage other find "$SV" -maxdepth 1 -name '*.md' ! -name '_*' || return 1
    emit "total papers: $(lines_in "$OUT")"
    stage other find "$SV" -maxdepth 1 -name '*.md' ! -name '_*' -mtime -7 || return 1
    emit "modified in the last 7 days: $(lines_in "$OUT")"
}

check_3() {
    stage grep grep -L "^integrated:" "${PAPERS[@]}" /dev/null || return 1
    local kept; kept=$(not_system "$(printf '%s\n' "$OUT" | sed '\#^/dev/null$#d')")
    emit "not integrated: $(lines_in "$kept")"
}

check_4() {
    local kept
    stage grep grep -L "^pmid:" "${PAPERS[@]}" /dev/null || return 1
    kept=$(not_system "$(printf '%s\n' "$OUT" | sed '\#^/dev/null$#d')")
    emit "missing PMID: $(lines_in "$kept")"
    stage grep grep -L "enrichment_status:" "${PAPERS[@]}" /dev/null || return 1
    kept=$(not_system "$(printf '%s\n' "$OUT" | sed '\#^/dev/null$#d')")
    emit "missing enrichment_status: $(lines_in "$kept")"
    stage grep grep -l "^enrichment_status: abstract-only" "${PAPERS[@]}" /dev/null || return 1
    kept=$(not_system "$OUT")
    emit "abstract-only: $(lines_in "$kept")"
    stage grep grep -l "^enrichment_status: failed" "${PAPERS[@]}" /dev/null || return 1
    kept=$(not_system "$OUT")
    emit "enrichment_status failed: $(lines_in "$kept")"
    if [ -n "$kept" ]; then emit "$kept"; fi
}

check_4a() {
    local failed f has_integrated has_keyfindings lines
    stage grep grep -l "^enrichment_status: failed" "${PAPERS[@]}" /dev/null || return 1
    failed=$(not_system "$OUT")
    [ -n "$failed" ] || return 0
    while IFS= read -r f; do
        stage grep grep -c "^integrated:" "$f" || return 1
        has_integrated=$OUT
        stage grep grep -c "^key_findings:" "$f" || return 1
        has_keyfindings=$OUT
        stage other wc -l "$f" || return 1
        lines=$(echo "$OUT" | awk '{print $1}')
        if [ "$has_integrated" -gt 0 ] && [ "$has_keyfindings" -gt 0 ] && [ "$lines" -gt 50 ]; then
            emit "STUCK FIELD (recommend frontmatter edit, not re-ingest): $(basename "$f")"
        else
            emit "REAL FAILURE (recommend re-ingest): $(basename "$f")"
        fi
    done <<< "$failed"
}

check_4b() {
    local f status lines
    for f in "${PAPERS[@]}"; do
        case "$(basename "$f")" in _*) continue ;; esac
        stage grep grep -m1 "^enrichment_status:" "$f" || return 1
        status=${OUT#enrichment_status: }
        if [ "$status" = "pmcid" ]; then
            stage other wc -l "$f" || return 1
            lines=$(echo "$OUT" | awk '{print $1}')
            if [ "$lines" -lt 50 ]; then
                emit "SUSPECT: $(basename "$f") ($lines lines, status=pmcid)"
            fi
        fi
    done
}

# Parse the sidecar as JSON. A byte-literal grep for each filename misses every non-ASCII name,
# because the sidecar is written with ensure_ascii=True (an accented name is stored escaped).
check_4c() {
    if [ ! -f "$NAV/_related-papers.json" ]; then emit "sidecar missing: $NAV/_related-papers.json"; return 0; fi
    stage other python3 -c '
import json, pathlib, sys
sidecar = json.load(open(pathlib.Path(sys.argv[1]) / "_related-papers.json", encoding="utf-8"))
vault = pathlib.Path(sys.argv[2])
total = missing = 0
for f in sorted(vault.glob("*.md")):
    if f.name.startswith("_"):
        continue
    with f.open(encoding="utf-8", errors="replace") as fh:
        if not any(line.startswith("integrated:") for line in fh):
            continue
    total += 1
    if f.name not in sidecar:
        missing += 1
print(f"Missing from sidecar: {missing} of {total} integrated")
' "$NAV" "$SV" || return 1
    emit "$OUT"
}

tag_frequencies() {
    sed 's/^tags:[[:space:]]*\[//; s/\]$//' | tr ',' '\n' \
        | sed 's/^[[:space:]]*//; s/[[:space:]]*$//; s/^"//; s/"$//' \
        | sed '/^$/d' | sort | uniq -c | sort -rn | sed -n '1,200p'
}
check_5a() {
    stage grep grep -h "^tags:" "${PAPERS[@]}" /dev/null || return 1
    [ -n "$OUT" ] || return 0
    local tags=$OUT
    stage other tag_frequencies <<< "$tags" || return 1
    emit "$OUT"
}

# Core and total come from each topic file's second line:
#   Generated: YYYY-MM-DD | Papers: 30 (core: 19, related: 11)
# Never count "**" entries: that counts core AND related papers and reports the inflated total.
check_5b() {
    local f name hdr core total rows=""
    for f in "${TOPICS[@]}"; do
        name=$(basename "$f" .md); name=${name#_topic-}
        stage other sed -n '2p' "$f" || return 1
        hdr=$OUT
        core=$(sed -n 's/.*core: \([0-9][0-9]*\).*/\1/p' <<< "$hdr")
        total=$(sed -n 's/.*Papers: \([0-9][0-9]*\).*/\1/p' <<< "$hdr")
        if [ -n "$core" ] && [ -n "$total" ] && [ "$core" -gt 0 ]; then
            stage other awk -v c="$core" -v t="$total" -v n="$name" 'BEGIN{printf "%d %d %.1f %s\n", c, t, t/c, n}' || return 1
            rows+="$OUT"$'\n'
        fi
    done
    emit "core total ratio name"
    if [ -n "$rows" ]; then
        stage other sort -rn <<< "${rows%$'\n'}" || return 1
        emit "$OUT"
    fi
}

check_5c() {
    local f name title
    for f in "${TOPICS[@]}"; do
        name=$(basename "$f" .md); name=${name#_topic-}
        stage other sed -n '1{s/^# *//;p;}' "$f" || return 1
        title=$OUT
        emit "  $name: $title"
    done
}

# Papers added since the PREVIOUS report. Anchored on that report file, not on a date string:
# a batch that lands at 00:11 is newer than its own date at 00:00, which inflates the count.
check_5d() {
    local reports=() r prev=""
    shopt -s nullglob
    reports=("$HR"/vault-health-report-*.md)
    shopt -u nullglob
    for r in "${reports[@]}"; do
        case "$r" in *"$TODAY"*) ;; *) prev=$r ;; esac
    done
    if [ -z "$prev" ]; then emit "no previous report"; return 0; fi
    stage other find "$SV" -maxdepth 1 -name '*.md' ! -name '_*' -newer "$prev" || return 1
    emit "previous report: $(basename "$prev")"
    emit "papers newer than the previous report: $(lines_in "$OUT")"
}

check_6() {
    stage other "$QMD_WRAPPER" status || return 1
    emit "$OUT"
}

# QMD stores paths lowercased, with each run of separators turned into one hyphen. A file named
# Smith-2020-Some_title.md is indexed as smith-2020-some-title.md. Join on the normalized form.
check_6_0() {
    local rows
    stage other sqlite3 -readonly -separator $'\t' "$INDEX" \
        "SELECT id, collection, path, active FROM documents WHERE active=1 AND collection='$COLLECTION'" || return 1
    rows=$OUT
    stage other python3 -c '
import pathlib, re, sys
def norm(name):
    return re.sub(r"(?:[^\w.]|_)+", "-", name.lower())
names = {norm(p.name) for p in pathlib.Path(sys.argv[1]).glob("*.md")}
found = False
for line in sys.stdin:
    line = line.rstrip("\n")
    if not line:
        continue
    doc_id, collection, path, _ = line.split("\t")
    if norm(path) not in names:
        print(f"ORPHAN CANDIDATE: {doc_id} {collection} {path}")
        found = True
if not found:
    print("no orphan candidates")
' "$SV" <<< "$rows" || return 1
    emit "$OUT"
}

check_6b_storage() {
    stage other sqlite3 -readonly "$INDEX" \
        "SELECT 'vec_rowids', COUNT(*) FROM vectors_vec_rowids UNION ALL SELECT 'content_vectors', COUNT(*) FROM content_vectors UNION ALL SELECT 'unique_hashes', COUNT(DISTINCT hash) FROM content_vectors;" || return 1
    emit "### row counts"
    emit "$OUT"
    stage other sqlite3 -readonly "$INDEX" "SELECT model, COUNT(*) FROM content_vectors GROUP BY model" || return 1
    emit "### embedding model labels"
    emit "$OUT"
    stage other sqlite3 -readonly "$INDEX" \
        "SELECT d.collection, d.path, cv.hash, COUNT(*) AS actual, MAX(cv.seq)+1 AS expected, (MAX(cv.seq)+1) - COUNT(*) AS gap FROM content_vectors cv JOIN documents d ON d.hash = cv.hash AND d.active = 1 GROUP BY cv.hash HAVING COUNT(*) < MAX(cv.seq) + 1 ORDER BY gap DESC;" || return 1
    emit "### per-hash seq gaps (collection|path|hash|actual|expected|gap)"
    emit "rows: $(lines_in "$OUT")"
    if [ -n "$OUT" ]; then emit "$OUT"; fi
}

# The only off-host call in the librarian job: one embedding of a fixed literal query. No model
# text ever reaches it.
vsearch_fixed() { "$QMD_WRAPPER" vsearch "$VSEARCH_QUERY" -c "$COLLECTION" -n 2 2>&1; }
check_6b_vsearch() {
    emit "query: vsearch \"$VSEARCH_QUERY\" -c $COLLECTION -n 2"
    stage other vsearch_fixed || { emit "$OUT"; return 1; }
    stage other sed -n '1,20p' <<< "$OUT" || return 1
    emit "$OUT"
}

check_6c() {
    local churn new
    stage other find "$SV" -maxdepth 1 -name '*.md' ! -name '_*' -mtime -1 || return 1
    churn=$(lines_in "$OUT")
    stage other find "$SV" -maxdepth 1 -name '*.md' ! -name '_*' -ctime -1 || return 1
    new=$(lines_in "$OUT")
    emit "Modified in last 24h: $churn (new: $new, re-written: $((churn - new)))"
    stage other find "$SV" -maxdepth 1 -name '*.md' ! -name '_*' -mtime -1 -printf '%T+ %p\n' || return 1
    if [ -n "$OUT" ]; then
        local listing=$OUT
        stage other sort <<< "$listing" || return 1
        listing=$OUT
        stage other sed -n '1,20p' <<< "$listing" || return 1
        emit "$OUT"
    fi
}

check_6d() {
    if [ ! -f "$SYNC_LOG" ]; then log_missing "$SYNC_SRC"; return 0; fi
    last_run_slice "$SYNC_LOG" "^=== Vault Sync Started" || return 1
    if [ -z "$SLICE" ]; then emit "could not isolate the most recent sync run"; return 0; fi
    stage grep grep -E "Embedded [0-9]+ chunks" <<< "$SLICE" || return 1
    if [ -n "$OUT" ]; then emit "$(last_line "$OUT")"; else emit "no 'Embedded N chunks' line in the most recent sync run"; fi
}

# Count 429s only in the most recent run of each log. The sync marker is matched as a prefix:
# the real line is "=== Vault Sync Started: <date> ===", so an exact "=== Vault Sync Started ==="
# pattern never matches and the count silently never runs.
check_6e() {
    emit "=== sync-vault log ==="
    if [ -f "$SYNC_LOG" ]; then
        last_run_slice "$SYNC_LOG" "^=== Vault Sync Started" || return 1
        if [ -n "$SLICE" ]; then
            stage grep grep -cE "429|RESOURCE_EXHAUSTED" <<< "$SLICE" || return 1
            emit "  429 count in most recent sync: $OUT"
            # Every ERROR/FATAL line, never a tail: a run of per-paper errors
            # late in the log used to push a failed step out of the report.
            # Identical lines are shown once with a count.
            stage grep grep -E "ERROR|FATAL" <<< "$SLICE" || return 1
            local errors=$OUT
            emit "  ERROR lines in most recent sync: $(lines_in "$errors")"
            if [ -n "$errors" ]; then
                stage other awk '{ if (!c[$0]++) line[++n] = $0 }
                    END { for (i = 1; i <= n; i++) print line[i] (c[line[i]] > 1 ? "  (x" c[line[i]] ")" : "") }' <<< "$errors" || return 1
                emit "$OUT"
            fi
            stage grep grep -iE "error|fail" <<< "$SLICE" || return 1
            local others=$OUT
            stage grep grep -vE "ERROR|FATAL" <<< "$others" || return 1
            others=$OUT
            if [ -n "$others" ]; then
                stage other tail -5 <<< "$others" || return 1
                emit "  other lines mentioning an error or failure (last 5):"
                emit "$OUT"
            fi
        else
            emit "  could not isolate most recent sync run; not counting 429s (would mix history)"
        fi
    else
        log_missing "$SYNC_SRC"
    fi
    emit "=== other-collection embed log ==="
    if [ -z "$OTHER_SRC" ]; then
        emit "  not configured (set OTHER_EMBED_LOG to watch a second collection's embed cron)"
    elif [ -f "$OTHER_LOG" ]; then
        last_run_slice "$OTHER_LOG" "^(Chunking [0-9]+ documents|✓ All content hashes already have embeddings)" || return 1
        if [ -n "$SLICE" ]; then
            stage grep grep -cE "429|RESOURCE_EXHAUSTED" <<< "$SLICE" || return 1
            emit "  429 count in most recent run: $OUT"
            stage grep grep -c "All content hashes already have embeddings" <<< "$SLICE" || return 1
            if [ "$OUT" -gt 0 ]; then emit "  most recent run: CLEAN (nothing to embed)"; fi
        else
            emit "  could not isolate most recent run; not counting 429s (would mix history)"
        fi
    else
        log_missing "$OTHER_SRC"
    fi
}

check_6e_model() {
    stage grep grep "QMD_EMBED_MODEL" "$QMD_WRAPPER" || return 1
    emit "$OUT"
    emit "QMD_EMBED_MODEL in the environment: ${QMD_EMBED_MODEL:-unset (wrapper default applies)}"
}

# integrated: holds a date, so match the key, never "integrated: true".
check_6f() {
    local new integrated fulltext
    stage other find "$SV" -maxdepth 1 -name '*.md' ! -name '_*' -ctime -1 || return 1
    new=$(lines_in "$OUT")
    stage other find "$SV" -maxdepth 1 -name '*.md' ! -name '_*' -ctime -1 -exec grep -l "^integrated:" {} \; || return 1
    integrated=$(lines_in "$OUT")
    stage other find "$SV" -maxdepth 1 -name '*.md' ! -name '_*' -ctime -1 -exec grep -L "^enrichment_status: abstract-only" {} \; || return 1
    fulltext=$(lines_in "$OUT")
    emit "New in last 24h: $new (integrated: $integrated, with full text: $fulltext)"
}

check_7() {
    stage other crontab -l || return 1
    local tab=$OUT
    stage grep grep -E "sync-vault|integrate|embed|librarian|digest" <<< "$tab" || return 1
    if [ -n "$OUT" ]; then emit "$OUT"; fi
}

check_7a() {
    if [ -f "$LIBRARIAN_LOG" ]; then
        stage grep grep -c "Vault Librarian Started: $TODAY" "$LIBRARIAN_LOG" || return 1
        emit "Started lines for today: $OUT"
    else
        emit "Started lines for today: 0 (no librarian log yet)"
    fi
    emit "wrapper PID (this run): $WRAPPER_PID"
}

check_8a() {
    if [ ! -d "$RUNS_DIR" ]; then emit "research digest not configured (no $RUNS_DIR)"; return 0; fi
    local listing d latest="" report
    stage other ls -t "$RUNS_DIR" || return 1
    listing=$OUT
    while IFS= read -r d; do
        if [ -n "$d" ] && [ -f "$RUNS_DIR/$d/run-report.json" ]; then latest=$d; break; fi
    done <<< "$listing"
    if [ -z "$latest" ]; then emit "No run-report.json found in any run dir."; return 0; fi
    report="$RUNS_DIR/$latest/run-report.json"
    emit "latest run report: $report"
    stage other cat "$report" || return 1
    emit "$OUT"
    stage other python3 -c '
import json, sys
WATCHLIST = {"abort", "partial", "supabase-unconfigured"}
events = json.load(open(sys.argv[1]))["events"]
flagged = [e for e in events if e.get("result") in WATCHLIST]
print(f"Total events: {len(events)} | Flagged: {len(flagged)}")
for e in flagged:
    stage, kind, result = e.get("stage", "?"), e.get("kind", "?"), e.get("result")
    reason = "reason=" + str(e.get("reason")) + " " if e.get("reason") else ""
    failed = ""
    if "scoringFailed" in e or "summaryFailed" in e:
        scoring, summary = e.get("scoringFailed", 0), e.get("summaryFailed", 0)
        failed = f"failed={scoring}+{summary} "
    print(f"  {stage}/{kind}: {result} {reason}{failed}")
' "$report" || return 1
    emit "$OUT"
}

check_8b() {
    if [ ! -d "$RUNS_DIR" ]; then emit "research digest not configured (no $RUNS_DIR)"; return 0; fi
    stage other ls -1 "$RUNS_DIR" || return 1
    local total; total=$(lines_in "$OUT")
    stage other ls -t "$RUNS_DIR" || return 1
    emit "Total run dirs: $total  | Oldest: $(last_line "$OUT")"
}

# PaperQA2 cruft is measured as index bytes per paper against a baseline recorded right after a
# rebuild. There is no elapsed-time schedule; a day counter is noise.
check_9a() {
    local size papers kept
    if [ ! -f "$PKL" ]; then emit "PaperQA2 index not found at $PKL"; return 0; fi
    stage other wc -c < "$PKL" || return 1
    size=$(echo "$OUT" | tr -d ' ')
    kept=$(not_system "$(printf '%s\n' "${PAPERS[@]}")")
    papers=$(lines_in "$kept")
    if [ "$papers" -gt 0 ]; then
        emit "docs.pkl: $((size/1024/1024)) MB / $papers papers = $((size/papers/1024)) KB per paper"
    else
        emit "docs.pkl: $((size/1024/1024)) MB / 0 papers"
    fi
    emit "baseline KB per paper after the last rebuild: ${PQA_BASELINE_KB_PER_PAPER:-not recorded}"
    if [ -f "$SYNC_LOG" ]; then
        stage grep grep -o "Loaded: [0-9,]* papers already indexed" "$SYNC_LOG" || return 1
        if [ -n "$OUT" ]; then emit "$(last_line "$OUT")"; fi
    else
        log_missing "$SYNC_SRC"
    fi
}

check_9b() {
    if [ ! -f "$SYNC_LOG" ]; then log_missing "$SYNC_SRC"; return 0; fi
    last_run_slice "$SYNC_LOG" "^=== Vault Sync Started" || return 1
    [ -n "$SLICE" ] || return 0
    stage grep grep -niE "title-only|auto-resolve|auto resolved|duplicate" <<< "$SLICE" || return 1
    if [ -n "$OUT" ]; then
        local hits=$OUT
        stage other tail -30 <<< "$hits" || return 1
        emit "$OUT"
    fi
}

# ── run ──────────────────────────────────────────────────────────────────────

{
    echo "# Librarian facts"
    echo
    echo "date: $TODAY"
    echo "generated: $(date '+%F %T')"
    echo
} > "$FACTS"

run_check "0 paths" check_0
run_check "1 pipeline ran" check_1
run_check "2 counts" check_2
run_check "3 backlog" check_3
run_check "4 metadata" check_4
run_check "4a stuck fields" check_4a
run_check "4b false full text" check_4b
run_check "4c sidecar coverage" check_4c
run_check "5a tag frequencies" check_5a
run_check "5b cluster sizes" check_5b
run_check "5c cluster headers" check_5c
run_check "5d rebuild check" check_5d
run_check "6 index status" check_6
run_check "6.0 orphan candidates" check_6_0
run_check "6b storage" check_6b_storage
run_check "6b vsearch" check_6b_vsearch
run_check "6c churn" check_6c
run_check "6d spend" check_6d
run_check "6e 429 signal" check_6e
run_check "6e model guard" check_6e_model
run_check "6f new papers" check_6f
run_check "7 cron" check_7
run_check "7a self-detection" check_7a
run_check "8a latest digest run" check_8a
run_check "8b retention" check_8b
run_check "9a PaperQA cruft" check_9a
run_check "9b duplicates" check_9b

echo "vault-health-collect: wrote $FACTS"
