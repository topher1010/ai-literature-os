#!/usr/bin/env python3
"""
extract-organism.py: multi-valued organism facet for vault papers, from raw
PubMed MeSH check-tags, written to a NAV_DIR sidecar ($NAV_DIR/_organism-facet.json).

Organism is an orthogonal FACET, not a partition axis: a translational paper is
tagged with every organism it studies (e.g. ["human", "mouse"]). Use it to
filter or label topic clusters, or to answer "which of my papers are human
studies?" without re-reading every note.

Why raw MeSH and not a curated `subtopics:` field: curated lists usually drop
the generic check-tags (Humans, Mice, Rats), which are exactly the organism
signal. The script reads MeSH straight from PubMed, scoped to each article's
own MedlineCitation/MeshHeadingList (never a bare `.//` search, which would
also match headings from cited references). Papers with no MeSH (preprints,
not yet indexed) fall back to keyword matching over the first part of the note.

Why a sidecar and not paper frontmatter: writing to paper YAML changes the file
hash and re-triggers embedding on the next sync. Derived artifacts belong in
NAV_DIR, which is not QMD-indexed.

Cost: zero LLM calls. One batched E-utilities POST per 200 PMIDs. Honours
NCBI_API_KEY if set. Not part of the nightly cron by default; run it on demand,
or add it to the sync once something consumes the sidecar.

Required env: VAULT_DIR. Optional: NAV_DIR (default: $VAULT_DIR/../nav),
NCBI_API_KEY.

Usage:
  extract-organism.py                 # fetch + write sidecar
  extract-organism.py --dry-run       # fetch + report, no writes
  extract-organism.py --limit 100     # sample run
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from defusedxml import ElementTree as ET
except ImportError:  # hardening is preferred but not required to run
    import xml.etree.ElementTree as ET

VAULT_DIR = Path(os.environ.get("VAULT_DIR") or sys.exit("ERROR: VAULT_DIR not set in environment")).expanduser()
NAV_DIR = Path(os.environ.get("NAV_DIR", str(VAULT_DIR.parent / "nav"))).expanduser()
SIDECAR = NAV_DIR / "_organism-facet.json"
NCBI_API_KEY = os.environ.get("NCBI_API_KEY", "")

NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
RATE_LIMIT_DELAY = 0.12 if NCBI_API_KEY else 0.4   # NCBI: 10 req/s with a key, 3 without
BATCH_SIZE = 200

# MeSH descriptor -> organism facet value.
# Exact-match check-tags first; substring patterns handled in map_descriptor().
CHECK_TAGS = {
    "humans": "human",
    "mice": "mouse",
    "rats": "rat",
    "zebrafish": "zebrafish",
    "chickens": "chicken",
    "swine": "pig",
    "sheep": "sheep",
    "cattle": "cattle",
    "dogs": "dog",
    "cats": "cat",
    "rabbits": "rabbit",
    "guinea pigs": "guinea-pig",
    "horses": "horse",
    "goats": "goat",
    "ferrets": "ferret",
    "hamsters": "hamster",
    "gerbillinae": "gerbil",
}

# Substring patterns -> facet value (genus-level MeSH descriptors).
GENUS_PATTERNS = [
    (r"\bdrosophila\b", "drosophila"),
    (r"\bcaenorhabditis\b", "c-elegans"),
    (r"\bsaccharomyces\b|\byeasts?\b", "yeast"),
    (r"\bxenopus\b", "xenopus"),
    (r"\bdanio\b", "zebrafish"),
    (r"\bmacaca\b|\bpapio\b|\bprimates\b|\bhaplorhini\b|\bcallithrix\b", "non-human-primate"),
    (r"\bmurinae\b|\bmus\b(?!c)", "mouse"),
    (r"\brattus\b", "rat"),
    (r"\bcricetinae\b|\bmesocricetus\b", "hamster"),
    (r"\bzebrafish\b", "zebrafish"),
]

# In-vitro / cell-system descriptors. Recorded as a facet value, and used as the
# sole value only when no organism check-tag is present.
INVITRO_PATTERNS = [
    r"^cells, cultured$",
    r"^cell line",
    r"^hek293 cells$",
    r"^hela cells$",
    r"^3t3-l1 cells$",
    r"^cos cells$",
    r"^cho cells$",
    r"^organoids$",
    r"^primary cell culture$",
    r"^induced pluripotent stem cells$",
]

# Keyword fallback for papers with no MeSH at all (preprints, un-indexed).
FALLBACK_PATTERNS = [
    (r"\bdrosophila\b|\bfruit ?fl(y|ies)\b", "drosophila"),
    (r"\bc\.? ?elegans\b|\bcaenorhabditis\b|\bnematode\b", "c-elegans"),
    (r"\bzebrafish\b|\bdanio rerio\b", "zebrafish"),
    (r"\bmice\b|\bmouse\b|\bmurine\b|\bc57bl\b|\bknockout mice\b", "mouse"),
    (r"\brats?\b|\bsprague[- ]dawley\b|\bwistar\b|\blong[- ]evans\b", "rat"),
    (r"\bhumans?\b|\bpatients?\b|\bparticipants?\b|\bsubjects?\b|\bmen and women\b|\bclinical trial\b|\bcohort\b", "human"),
    (r"\bnon-?human primates?\b|\bmacaque\b|\brhesus\b|\bbaboon\b", "non-human-primate"),
    (r"\byeast\b|\bsaccharomyces\b", "yeast"),
    (r"\bpigs?\b|\bswine\b|\bporcine\b", "pig"),
]


def ncbi_post(endpoint: str, params: dict) -> bytes:
    """POST to E-utilities (POST so large PMID batches don't blow the URL length)."""
    if NCBI_API_KEY:
        params = {**params, "api_key": NCBI_API_KEY}
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"{NCBI_BASE}/{endpoint}", data=data)
    req.add_header("User-Agent", "ai-literature-os-organism-facet/1.0")
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def map_descriptor(name: str) -> set[str]:
    """Map one MeSH descriptor to zero or more organism facet values."""
    low = name.strip().lower()
    out = set()
    if low in CHECK_TAGS:
        out.add(CHECK_TAGS[low])
        return out
    for pat, val in GENUS_PATTERNS:
        if re.search(pat, low):
            out.add(val)
    for pat in INVITRO_PATTERNS:
        if re.search(pat, low):
            out.add("cell-in-vitro")
    return out


def collect_pmids() -> dict[str, str]:
    """Map pmid -> vault filename, reading only the frontmatter block."""
    out = {}
    for path in sorted(VAULT_DIR.glob("*.md")):
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                if fh.readline().strip() != "---":
                    continue
                for line in fh:
                    s = line.rstrip("\n")
                    if s.strip() in ("---", "..."):
                        break
                    m = re.match(r"^pmid:\s*['\"]?(\d+)['\"]?\s*$", s)
                    if m:
                        out[m.group(1)] = path.name
                        break
        except OSError:
            continue
    return out


def parse_batch(xml_bytes: bytes) -> dict[str, dict]:
    """Parse an efetch response into {pmid: {organism, mesh_present, descriptors}}.

    Scoped per PubmedArticle and per MedlineCitation; never `.//`, which would
    also match IDs and headings belonging to cited references.
    """
    results = {}
    root = ET.fromstring(xml_bytes)
    for art in root.iter("PubmedArticle"):
        cit = art.find("MedlineCitation")
        if cit is None:
            continue
        pmid_el = cit.find("PMID")
        if pmid_el is None or not (pmid_el.text or "").strip():
            continue
        pmid = pmid_el.text.strip()

        descriptors = []
        mhl = cit.find("MeshHeadingList")
        if mhl is not None:
            for mh in mhl.findall("MeshHeading"):
                dn = mh.find("DescriptorName")
                if dn is not None and dn.text:
                    descriptors.append(dn.text.strip())

        organisms = set()
        for d in descriptors:
            organisms |= map_descriptor(d)

        # "cell-in-vitro" is only meaningful on its own; drop it when a real
        # organism is present (a mouse study using cultured cells is a mouse study).
        if organisms - {"cell-in-vitro"}:
            organisms.discard("cell-in-vitro")

        results[pmid] = {
            "organism": sorted(organisms),
            "mesh_present": bool(descriptors),
            "source": "mesh" if organisms else ("mesh-no-organism" if descriptors else "no-mesh"),
        }
    return results


def fallback_from_text(path: Path) -> list[str]:
    """Keyword fallback over title + abstract + key_findings for non-MeSH papers."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:6000].lower()
    except OSError:
        return []
    found = set()
    for pat, val in FALLBACK_PATTERNS:
        if re.search(pat, text):
            found.add(val)
    return sorted(found)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="Report only, no sidecar write")
    ap.add_argument("--limit", type=int, help="Only process the first N PMIDs")
    args = ap.parse_args()

    pmid_map = collect_pmids()
    pmids = sorted(pmid_map)
    if args.limit:
        pmids = pmids[: args.limit]
    print(f"Vault papers with PMID: {len(pmids)}", file=sys.stderr)

    fetched: dict[str, dict] = {}
    for i in range(0, len(pmids), BATCH_SIZE):
        batch = pmids[i : i + BATCH_SIZE]
        print(f"  efetch {i + 1}-{i + len(batch)} of {len(pmids)}...", file=sys.stderr)
        try:
            xml_bytes = ncbi_post("efetch.fcgi", {
                "db": "pubmed", "id": ",".join(batch), "retmode": "xml",
            })
            fetched.update(parse_batch(xml_bytes))
        except Exception as exc:  # noqa: BLE001 - report and continue to next batch
            print(f"    batch failed: {exc}", file=sys.stderr)
        time.sleep(RATE_LIMIT_DELAY)

    # Assemble records, applying the keyword fallback where MeSH gave nothing.
    records = {}
    counts = {"mesh": 0, "fallback": 0, "none": 0}
    for pmid in pmids:
        fname = pmid_map[pmid]
        rec = fetched.get(pmid)
        if rec and rec["organism"]:
            records[fname] = {"pmid": pmid, "organism": rec["organism"], "source": "mesh"}
            counts["mesh"] += 1
            continue
        fb = fallback_from_text(VAULT_DIR / fname)
        if fb:
            records[fname] = {"pmid": pmid, "organism": fb, "source": "keyword-fallback"}
            counts["fallback"] += 1
        else:
            records[fname] = {"pmid": pmid, "organism": [], "source": "unresolved"}
            counts["none"] += 1

    total = len(records)
    if total == 0:
        print("No vault papers with a PMID; nothing to do.", file=sys.stderr)
        return 0
    resolved = counts["mesh"] + counts["fallback"]
    print("\n=== Organism facet coverage ===", file=sys.stderr)
    print(f"  from raw MeSH:      {counts['mesh']} ({counts['mesh'] / total:.1%})", file=sys.stderr)
    print(f"  keyword fallback:   {counts['fallback']} ({counts['fallback'] / total:.1%})", file=sys.stderr)
    print(f"  unresolved:         {counts['none']} ({counts['none'] / total:.1%})", file=sys.stderr)
    print(f"  TOTAL RESOLVED:     {resolved}/{total} ({resolved / total:.1%})", file=sys.stderr)

    dist: dict[str, int] = {}
    multi = 0
    for r in records.values():
        if len(r["organism"]) > 1:
            multi += 1
        for o in r["organism"]:
            dist[o] = dist.get(o, 0) + 1
    print("\n=== Organism distribution (papers may count in several) ===", file=sys.stderr)
    for o, n in sorted(dist.items(), key=lambda kv: -kv[1]):
        print(f"  {o:<20} {n}", file=sys.stderr)
    print(f"\n  multi-organism papers: {multi} ({multi / total:.1%})", file=sys.stderr)

    if args.dry_run:
        print("\n[dry-run] no sidecar written", file=sys.stderr)
        return 0

    NAV_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1,
        "note": "Derived organism facet from raw PubMed MeSH check-tags. "
                "Multi-valued: a translational paper carries every organism it studies.",
        "counts": counts,
        "distribution": dist,
        "papers": records,
    }
    SIDECAR.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    print(f"\nWrote {SIDECAR} ({len(records)} papers)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
