#!/usr/bin/env python3
"""
pqa-query.py — Query the vault using PaperQA2.

Loads the pre-built index from $PQA_INDEX_DIR/docs.pkl and runs a deep
synthesis query with passage-level citations.

Use for: multi-paper synthesis, mechanism questions, gap analysis.
Use QMD instead for: quick keyword lookup, finding specific papers.

Required env: OPENROUTER_API_KEY.
Optional env:
    OPENROUTER_API_KEY_PAPERQA — separate billing key for PaperQA2 calls;
                                 overrides OPENROUTER_API_KEY when set.
    PQA_INDEX_DIR              — path to index dir (default: $NAV_DIR/paperqa-index).
    NAV_DIR                    — used to derive PQA_INDEX_DIR if unset.
    PQA_LLM                    — answer-synthesis model.
    PQA_SUMMARY_LLM            — evidence-summary model.
    PQA_EMBEDDING_MODEL        — embedding model.

Usage:
    pqa-query.py "What is the mechanism by which X induces Y?"
"""

import asyncio
import os
import pickle  # noqa: S403 - PaperQA2's index format requires this
import sys
from pathlib import Path


def _env_path(name, required=True, default=None):
    v = os.environ.get(name)
    if v:
        return Path(v).expanduser()
    if default is not None:
        return default
    if required:
        sys.exit(f"ERROR: {name} not set in environment")
    return None


if len(sys.argv) < 2:
    print('Usage: pqa-query.py "your question here"')
    sys.exit(1)

QUERY = " ".join(sys.argv[1:])

# Prefer the PaperQA-dedicated OpenRouter key (separate billing line) when set,
# otherwise fall back to the shared OPENROUTER_API_KEY.
if os.environ.get("OPENROUTER_API_KEY_PAPERQA"):
    os.environ["OPENROUTER_API_KEY"] = os.environ["OPENROUTER_API_KEY_PAPERQA"]

if not os.environ.get("OPENROUTER_API_KEY"):
    sys.exit("ERROR: OPENROUTER_API_KEY not set in environment")

NAV_DIR = _env_path("NAV_DIR", required=False)
INDEX_DIR = _env_path(
    "PQA_INDEX_DIR",
    default=(NAV_DIR / "paperqa-index") if NAV_DIR else None,
)
if INDEX_DIR is None:
    sys.exit("ERROR: PQA_INDEX_DIR or NAV_DIR must be set")

INDEX_FILE = INDEX_DIR / "docs.pkl"

import litellm  # noqa: E402
from paperqa import Settings  # noqa: E402
from paperqa.settings import MultimodalOptions, ParsingSettings  # noqa: E402

# Register OpenRouter prices so litellm populates per-call response_cost,
# which PaperQA2 aggregates into session.cost. Register BOTH the
# openrouter/... slug passed in and the anthropic/... form litellm normalizes
# it to internally; with only one registered, cost lookup silently returns 0
# and the run prints "Cost: $0.0000". If you change PQA_LLM or
# PQA_SUMMARY_LLM, add both forms of the new model here. The OpenRouter
# dashboard is the authoritative billing source; these prices are a local
# estimate and may drift if OpenRouter adjusts pricing.
_OR_PRICES = {
    "openrouter/anthropic/claude-sonnet-5.5": (2e-6, 10e-6),
    "openrouter/anthropic/claude-haiku-4.5": (1e-6, 5e-6),
    "anthropic/claude-sonnet-5.5": (2e-6, 10e-6),
    "anthropic/claude-4.5-haiku-20251001": (1e-6, 5e-6),
}
litellm.register_model({
    name: {
        "input_cost_per_token": ip,
        "output_cost_per_token": op,
        "litellm_provider": "openrouter",
        "mode": "chat",
    }
    for name, (ip, op) in _OR_PRICES.items()
})

SETTINGS = Settings(
    llm=os.environ.get("PQA_LLM", "openrouter/anthropic/claude-sonnet-5.5"),
    summary_llm=os.environ.get(
        "PQA_SUMMARY_LLM", "openrouter/anthropic/claude-haiku-4.5"
    ),
    embedding=os.environ.get(
        "PQA_EMBEDDING_MODEL", "openrouter/google/gemini-embedding-2-preview"
    ),
    verbosity=0,
    parsing=ParsingSettings(
        use_doc_details=False,
        multimodal=MultimodalOptions.OFF,
    ),
)


async def main():
    if not INDEX_FILE.exists():
        print(f"Index not found: {INDEX_FILE}")
        print("Run paperqa-index.py first to build the index.")
        sys.exit(1)

    print(f"Loading index from {INDEX_FILE}...")
    with open(INDEX_FILE, "rb") as f:
        docs = pickle.load(f)  # noqa: S301
    print(f"Loaded {len(docs.docs)} papers, {len(docs.texts)} chunks")
    print(f"\nQuery: {QUERY}\n")

    session = await docs.aquery(QUERY, settings=SETTINGS)

    print("=" * 60)
    print("ANSWER")
    print("=" * 60)
    print(session.answer)
    print()
    print("=" * 60)
    print("REFERENCES")
    print("=" * 60)
    if session.references:
        for ref in session.references.strip().split("\n"):
            if ref.strip():
                print(ref)
    else:
        print("(no references returned)")

    cost = float(getattr(session, "cost", 0.0) or 0.0)
    print()
    print(f"Cost: ${cost:.4f} (local estimate; OpenRouter dashboard is authoritative)")


if __name__ == "__main__":
    asyncio.run(main())
