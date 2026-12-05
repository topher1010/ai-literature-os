#!/usr/bin/env bash
# qmd-openrouter.sh — QMD wrapper that routes embeddings through OpenRouter
# instead of the local GGUF embeddinggemma that QMD ships with.
#
# Why: the local model is fine for casual use but is not what you want for a
# vault you'll be querying for years. Also the local model is small (768-dim);
# we want the 3072-dim Gemini embedding via OpenRouter.
#
# Every QMD call that can embed (update, embed, vsearch, query, mcp) must go
# through this wrapper. Sourcing the env file alone is not enough: the env file
# holds keys, but OPENAI_BASE_URL and QMD_EMBED_MODEL are set only here. A bare
# `qmd embed` falls back to the 768-dim local model; the patched store.ts then
# refuses to write into the 3072-dim table (loud error), and an unpatched QMD
# silently drops it. Never "fix" that error with QMD_ALLOW_VEC_RECREATE=1;
# route the call through this wrapper instead.
#
# Reads OPENROUTER_API_KEY from $ENV_FILE (default: $HOME/.config/ai-literature-os.env).
#
# Usage:
#   qmd-openrouter.sh update && qmd-openrouter.sh embed --collection science
#   qmd-openrouter.sh vsearch "my query" -c science
#   qmd-openrouter.sh embed -f        # FULL re-embed of EVERY collection; manual,
#                                     # deliberate model migrations only, never cron
#
# Optional memory ceiling (Linux + systemd user session only, off by default):
#   QMD_MEM_MAX=10G qmd-openrouter.sh vsearch "query"
# QMD runs under Bun, which has no heap ceiling of its own, and a long-running
# QMD process (the MCP server especially) can grow until the kernel OOM killer
# takes the whole machine down. With QMD_MEM_MAX set, the call runs in a
# transient systemd scope with a hard MemoryMax, so a runaway becomes a QMD
# error instead of a frozen machine. Set the ceiling ABOVE QMD's real working
# set: `vsearch` peaks around 6.3 to 6.4 GB on a vault of ~1,500 papers and
# ~3,000 personal notes (keyword `search` is ~150 MB), so a 4G cap kills every
# vector search with rc 137. Measure yours with `/usr/bin/time -v`. A hard
# ceiling only: a soft MemoryHigh throttle makes QMD thrash and hang instead of
# failing fast. The wrapper probes for a working user bus first and falls back
# to an uncapped run when there is none (cron, ssh -T, systemd units), because
# an uncapped QMD beats one that cannot start.

set -euo pipefail

ENV_FILE="${ENV_FILE:-$HOME/.config/ai-literature-os.env}"
# set -a: export every variable the env file assigns, so child processes
# (the Python scripts) see VAULT_DIR, NAV_DIR, API keys and so on even when
# the file uses plain VAR=value lines without `export`.
if [ -f "$ENV_FILE" ]; then set -a; source "$ENV_FILE"; set +a; fi

: "${OPENROUTER_API_KEY:?OPENROUTER_API_KEY not set; configure in $ENV_FILE}"

# Bun (which qmd runs under) needs to be on PATH. Adjust if your bun lives elsewhere.
export PATH="${BUN_PATH:-$HOME/.bun/bin}:$PATH"

export OPENAI_BASE_URL="https://openrouter.ai/api/v1"
export OPENAI_API_KEY="$OPENROUTER_API_KEY"
export QMD_EMBED_MODEL="${QMD_EMBED_MODEL:-google/gemini-embedding-2-preview}"

QMD_MEM_MAX="${QMD_MEM_MAX:-}"
if [ -n "$QMD_MEM_MAX" ] && command -v systemd-run >/dev/null 2>&1 \
   && systemd-run --user --scope --quiet --collect -- true >/dev/null 2>&1; then
    # Probe passed: a user bus is reachable. Do not gate on the existence of
    # /run/user/<uid>/systemd; under `loginctl enable-linger` that directory
    # exists even when no bus is reachable, and an `exec systemd-run` that then
    # fails leaves no fallback.
    exec systemd-run --user --scope --quiet --collect \
        -p MemoryMax="$QMD_MEM_MAX" -p MemorySwapMax=0 \
        -- qmd "$@"
fi

exec qmd "$@"
