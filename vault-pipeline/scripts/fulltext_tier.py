#!/usr/bin/env python3
"""
fulltext_tier.py: canonical full-text reliability ranking for the vault.

This is the ONE place the full-text source ladder is defined. Every script that
decides whether to replace, delete, or upgrade a paper's body must consult this
function so the ladder is monotonic: text can only ever move *up* it, never down.

The ladder (weakest -> strongest):

    0  abstract-only / failed / no body
    1  PDF / Docling-extracted text     (lowest full text; may garble columns/tables)
    2  publisher-html                    (clean publisher full-text HTML or a saved
                                          .mhtml page; manual, human-in-the-loop)
    3  JATS / XML (PMC, Europe PMC, bioRxiv, arXiv, user-supplied XML)   (best)

Imported by add-paper.py, upgrade-stubs.py, extract-mhtml.py and
check-duplicates.py. The sibling import works because each script lives in the
same directory, which Python puts on sys.path[0] when the script is run.

Run directly for a self-check:  python3 fulltext_tier.py
"""

# enrichment_status values that represent clean structured XML (top tier)
XML_STATUSES = frozenset({
    "pmcid", "biorxiv", "epmc", "user-supplied-xml", "arxiv-preprint",
})

# Truthy representations of full_text across the (inconsistent) frontmatter parsers
_TRUE = frozenset({True, "true", "True", "yes", "1", 1})


def fulltext_tier(fm: dict) -> int:
    """Return the full-text reliability tier (0-3) for a paper's frontmatter dict.

    `fm` only needs the keys `enrichment_status` and `full_text`. Missing or odd
    values degrade gracefully to tier 0.
    """
    es = (fm.get("enrichment_status") or "")
    if isinstance(es, str):
        es = es.strip()
    if es in XML_STATUSES:
        return 3        # JATS / XML: best
    if es == "publisher-html":
        return 2        # clean publisher HTML
    if fm.get("full_text") in _TRUE:
        return 1        # PDF / Docling text
    return 0            # abstract-only / failed / no body


if __name__ == "__main__":
    # Self-check: prints the tier for a few crafted frontmatters.
    cases = [
        ({"enrichment_status": "pmcid", "full_text": True}, 3),
        ({"enrichment_status": "epmc", "full_text": True}, 3),
        ({"enrichment_status": "biorxiv", "full_text": True}, 3),
        ({"enrichment_status": "publisher-html", "full_text": True}, 2),
        ({"enrichment_status": "pubmed", "full_text": True}, 1),
        ({"enrichment_status": "llm", "full_text": "true"}, 1),
        ({"enrichment_status": "user-supplied-pdf", "full_text": True}, 1),
        ({"enrichment_status": "abstract-only", "full_text": False}, 0),
        ({"enrichment_status": "failed"}, 0),
        ({}, 0),
    ]
    ok = True
    for fm, expected in cases:
        got = fulltext_tier(fm)
        flag = "ok" if got == expected else "FAIL"
        if got != expected:
            ok = False
        print(f"  [{flag}] {fm} -> {got} (expected {expected})")
    raise SystemExit(0 if ok else 1)
