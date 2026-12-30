#!/usr/bin/env python3
"""
pubmed-helper.py — Skill-friendly wrapper around NCBI E-utilities.

Provides the small subset of PubMed operations that the vault skills need.
Replaces direct mcp__pubmed__* tool calls (no official PubMed MCP server
exists; third-party ones are buggy). Skills shell out to this via Bash.

Subcommands:
    search    — esearch: PMIDs for a query
    fetch     — efetch: bibliographic record for one or more PMIDs (JSON), with the
                whole abstract, publication types, and any retraction, expression
                of concern or correction
    pmc-fetch — efetch from PMC: full-text XML for a PMID with PMCID
    related   — elink: PMIDs related to one PMID
    by-doi    — esearch by DOI → PMID

Each subcommand prints JSON to stdout. Errors go to stderr with exit code 1.

Usage:
    pubmed-helper.py search "mitochondrial biogenesis" --retmax 20
    pubmed-helper.py fetch 39284561 38107294
    pubmed-helper.py pmc-fetch 39284561
    pubmed-helper.py related 39284561 --retmax 10
    pubmed-helper.py by-doi 10.1038/nature12373

Optional env: NCBI_API_KEY (lifts rate limit from 3/sec to 10/sec).
"""

import argparse
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from pubmed_record import parse_article

NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
RATE_LIMIT_DELAY = 0.4  # 3 req/sec without API key; lower if NCBI_API_KEY set


def ncbi_get(endpoint: str, params: dict) -> bytes:
    if api_key := os.environ.get("NCBI_API_KEY"):
        params = {**params, "api_key": api_key}
    url = f"{NCBI_BASE}/{endpoint}?{urlencode(params)}"
    delay = RATE_LIMIT_DELAY if "NCBI_API_KEY" not in os.environ else 0.12
    time.sleep(delay)
    try:
        with urlopen(url, timeout=30) as resp:
            return resp.read()
    except (HTTPError, URLError) as e:
        sys.exit(f"ERROR: NCBI {endpoint} failed: {e}")


def _text(el, tag: str, default: str = "") -> str:
    """Text of a field that never has markup. Titles and abstracts do: see
    pubmed_record.py."""
    found = el.find(tag)
    return (found.text or default) if found is not None and found.text else default


def cmd_search(args):
    data = ncbi_get("esearch.fcgi", {
        "db": "pubmed",
        "term": args.query,
        "retmode": "xml",
        "retmax": str(args.retmax),
        "sort": args.sort,
    })
    root = ET.fromstring(data)
    pmids = [el.text for el in root.findall(".//IdList/Id") if el.text]
    count = _text(root, "Count", "0")
    print(json.dumps({"query": args.query, "count": int(count), "pmids": pmids}, indent=2))


def cmd_fetch(args):
    pmids = ",".join(args.pmids)
    data = ncbi_get("efetch.fcgi", {"db": "pubmed", "id": pmids, "retmode": "xml"})
    root = ET.fromstring(data)
    out = []
    for art in root.findall(".//PubmedArticle"):
        parsed = parse_article(art)
        record = {"pmid": parsed["pmid"] or ""}
        if parsed["retracted"]:
            record["WARNING"] = "THIS PAPER IS RETRACTED. Do not cite it as evidence."
        record.update({
            "title": parsed.get("title", ""),
            "journal": parsed.get("journal", ""),
            "year": str(parsed.get("year") or ""),
            "doi": parsed.get("doi", ""),
            "pmcid": parsed.get("pmcid", ""),
            "publication_types": parsed["publication_types"],
            "retracted": parsed["retracted"],
            "notices": parsed["notices"],
            "authors": [],
            "abstract": parsed["abstract"],
        })
        for au in art.findall("MedlineCitation/Article/AuthorList/Author"):
            ln, fn = _text(au, "LastName"), _text(au, "ForeName")
            if ln:
                record["authors"].append(f"{ln} {fn[:1]}" if fn else ln)
        out.append(record)
    missing = [p for p in args.pmids if p not in {r["pmid"] for r in out}]
    if missing:
        print(f"WARNING: PubMed returned no record for: {' '.join(missing)}", file=sys.stderr)
    print(json.dumps(out, indent=2, ensure_ascii=False))


def cmd_pmc_fetch(args):
    fetch = ncbi_get("efetch.fcgi", {"db": "pubmed", "id": args.pmid, "retmode": "xml"})
    pmcid = ""
    # Same scoping fix as cmd_fetch: without it, an article that has no PMCID of its own
    # falls through to the first CITED REFERENCE's PMCID and silently fetches the wrong
    # paper's full text instead of erroring.
    for aid in ET.fromstring(fetch).findall(
        ".//PubmedArticle/PubmedData/ArticleIdList/ArticleId"
    ):
        if aid.get("IdType") == "pmc" and aid.text:
            pmcid = aid.text
            break
    if not pmcid:
        sys.exit(f"ERROR: PMID {args.pmid} has no PMCID (no PMC full text)")
    data = ncbi_get("efetch.fcgi", {"db": "pmc", "id": pmcid, "retmode": "xml"})
    sys.stdout.buffer.write(data)


def cmd_related(args):
    data = ncbi_get("elink.fcgi", {
        "dbfrom": "pubmed",
        "db": "pubmed",
        "id": args.pmid,
        "linkname": "pubmed_pubmed",
    })
    root = ET.fromstring(data)
    related = [
        el.text for el in root.findall(".//LinkSetDb/Link/Id")
        if el.text and el.text != args.pmid
    ][:args.retmax]
    print(json.dumps({"pmid": args.pmid, "related": related}, indent=2))


def cmd_by_doi(args):
    data = ncbi_get("esearch.fcgi", {
        "db": "pubmed",
        "term": f"{args.doi}[doi]",
        "retmode": "xml",
    })
    pmids = [el.text for el in ET.fromstring(data).findall(".//IdList/Id") if el.text]
    print(json.dumps({"doi": args.doi, "pmid": pmids[0] if pmids else None}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_search = sub.add_parser("search", help="esearch")
    p_search.add_argument("query")
    p_search.add_argument("--retmax", type=int, default=20)
    p_search.add_argument("--sort", default="relevance",
                          choices=["relevance", "pub_date", "first_author"])
    p_search.set_defaults(func=cmd_search)

    p_fetch = sub.add_parser("fetch", help="efetch (one or more PMIDs)")
    p_fetch.add_argument("pmids", nargs="+")
    p_fetch.set_defaults(func=cmd_fetch)

    p_pmc = sub.add_parser("pmc-fetch", help="PMC full-text XML (PMID with PMCID)")
    p_pmc.add_argument("pmid")
    p_pmc.set_defaults(func=cmd_pmc_fetch)

    p_rel = sub.add_parser("related", help="elink pubmed_pubmed")
    p_rel.add_argument("pmid")
    p_rel.add_argument("--retmax", type=int, default=10)
    p_rel.set_defaults(func=cmd_related)

    p_doi = sub.add_parser("by-doi", help="esearch by DOI → PMID")
    p_doi.add_argument("doi")
    p_doi.set_defaults(func=cmd_by_doi)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
