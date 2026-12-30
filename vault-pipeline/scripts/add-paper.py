#!/usr/bin/env python3
"""
add-paper.py — PMID-first intake for the vault.

For each paper: fetches PubMed metadata → checks PMC for full text → creates
vault markdown file. Skips papers already in the vault (matched by PMID or DOI).

Enrichment status set on output (best → weakest):
  pmcid:          full text from NCBI PMC JATS (best)
  epmc:           full text from Europe PMC JATS (same top tier; PMID-keyed)
  biorxiv:        full text from BioRxiv JATS XML
  publisher-html: clean full text from a publisher HTML page (manual --html only)
  abstract-only:  PubMed or RIS abstract only (no full text available)

See fulltext_tier.py for the canonical ladder. Automation pulls JATS/XML only;
publisher-html is a deliberate, manual one-off (--html).

Usage:
    python add-paper.py 12345678 87654321      # One or more PMIDs
    python add-paper.py --ris papers.ris       # Import from RIS file
    python add-paper.py --ris file.ris 12345   # Mix RIS + explicit PMIDs
    python add-paper.py --dry-run --ris f.ris  # Preview without writing
    python add-paper.py --biorxiv https://www.biorxiv.org/content/10.1234/2026.01.01.123456v1
    python add-paper.py --biorxiv 10.1234/2026.01.01.123456  # DOI directly
    python add-paper.py 10.1234/example.5678     # Published-journal DOI (resolved to a PMID)
    python add-paper.py --html https://publisher.example.org/articles/10.1234/example.5678
    python add-paper.py --via digest-save 12345678   # provenance label for the date-added sidecar

Positional identifiers may be bare PMIDs, PubMed URLs, doi.org URLs or bare
DOIs. DOIs are resolved to PMIDs via NCBI esearch; anything else is logged and
skipped (never passed to efetch, which silently answers PMID 10 for junk input).

Network lookups (NCBI, Europe PMC) retry timeouts, dropped connections, 429
and 5xx with backoff. A lookup that still FAILS is logged as LOOKUP FAILED,
the paper is written abstract-only, and the run summary lists those PMIDs; the
nightly upgrade-stubs.py re-checks every abstract-only stub, so nothing needs
a special status. One unexpected error on one paper never aborts the batch.

Exit code: 0 when nothing failed ("skipped, already in vault" counts as
success), 1 when any PMID or bioRxiv import failed, so an importer calling this
script never records a failed import as done.

Required env: VAULT_DIR.
Optional env: LOG_DIR (default: ${XDG_STATE_HOME:-~/.local/state}/ai-literature-os/logs),
NAV_DIR or ADDED_DATES_FILE (date-added sidecar location, see added_dates.py).

--html needs `pandoc` on PATH and `beautifulsoup4` installed.
"""

import argparse
import datetime
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.error import HTTPError
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import urlopen

# Date-added sidecar ($NAV_DIR/_added-dates.json). Telemetry only: a failure
# in this import or in the helper never changes the exit code, the output or the
# paper bytes. Entries are keyed by PMID (else DOI) and never overwritten.
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import added_dates as _added_dates
except Exception:  # pragma: no cover
    _added_dates = None
from jats_text import article_root, is_full_text, jats_to_markdown  # noqa: E402
from note_fields import notice_kind  # noqa: E402
from pubmed_record import parse_article, status_fields, without_labels  # noqa: E402
from text_compare import keeps_content, report_left_alone, share_found, text_runs  # noqa: E402

# How the paper got into the vault: "manual" (default), or a label an importer
# passes with --via (e.g. "digest-save"). Recorded in the sidecar, not the note.
ADDED_VIA = "manual"

# ── Configuration ──────────────────────────────────────────────────────────────

VAULT_DIR = Path(os.environ.get("VAULT_DIR") or sys.exit("ERROR: VAULT_DIR not set in environment")).expanduser()
LOG_DIR = Path(os.environ.get("LOG_DIR") or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ai-literature-os/logs").expanduser()
LOG_FILE = LOG_DIR / "add-paper.log"
NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
EPMC_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"
BIORXIV_API = "https://api.biorxiv.org/details"
RATE_LIMIT_DELAY = 0.4   # stay under 3 req/sec

FIELD_ORDER = [
    "pmid", "pmcid", "title", "authors", "year", "journal",
    "volume", "issue", "pages", "doi", "type", "publication_types", "retracted",
    "notices", "lab", "full_text",
    "enrichment_status", "status", "subtopics", "key_findings",
    "related_papers",
]


# ── Logging ────────────────────────────────────────────────────────────────────

def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass  # log dir may not exist; stdout still works


def _record_added(pmid, doi, outpath):
    """Record a newly created vault file in the sidecar. Never raises."""
    if _added_dates is None:
        return
    try:
        _added_dates.record_added(pmid, doi, Path(outpath).name, ADDED_VIA, log=log)
    except Exception as e:  # belt and braces; record_added already never raises
        try:
            log(f"  added-dates: not recorded ({e})")
        except Exception:
            pass


# ── RIS parsing ────────────────────────────────────────────────────────────────

def parse_ris(filepath):
    """Parse a RIS file. Returns list of dicts with keys: pmid, title, authors,
    abstract, year, doi, journal, volume, issue, pages, start_page, end_page."""
    records = []
    current = {}
    authors = []

    with open(filepath, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\r\n")
            # RIS tag format: "XX  - value"
            m = re.match(r'^([A-Z0-9]{2})\s{1,2}-\s*(.*)', line)
            if not m:
                # continuation of previous multi-line field (AB can wrap)
                if current.get("_last_key") == "abstract" and line.startswith("   "):
                    current["abstract"] = current.get("abstract", "") + " " + line.strip()
                continue
            tag, val = m.group(1), m.group(2).strip()

            if tag == "TY":
                current = {"type_tag": val}
                authors = []
            elif tag == "ER":
                current["authors"] = authors
                if current.get("pmid") or current.get("doi") or current.get("title"):
                    records.append(current)
                current = {}
                authors = []
            elif tag == "AU":
                # Endnote exports as "Last, First" — convert to "First Last"
                # Some other sources export as "First Last" already
                if "," in val:
                    parts = [p.strip() for p in val.split(",", 1)]
                    val = f"{parts[1]} {parts[0]}" if parts[1] else parts[0]
                # Skip "et al." placeholders
                if val.lower() not in ("et al.", "et al"):
                    authors.append(val)
            elif tag in ("PM", "PMID", "AN"):
                # PM/PMID = explicit PubMed ID tag. AN = accession number, which
                # is the PMID in an Endnote export from PubMed and some other
                # database's number elsewhere; resolve_ris() checks the title.
                if val.strip().isdigit() and (tag != "AN" or not current.get("pmid")):
                    current["pmid"] = val.strip()
                    current["pmid_is_explicit"] = tag != "AN"
            elif tag == "UR":
                m = re.search(r"doi\.org/(10\.\d+/\S+)", val)
                if m and not current.get("doi"):
                    current["doi"] = m.group(1)
                m = re.search(r"pubmed(?:\.gov|\.ncbi\.nlm\.nih\.gov)?/(\d+)", val)
                if m and not current.get("pmid"):
                    current["pmid"], current["pmid_is_explicit"] = m.group(1), True
            elif tag == "C2":
                # C2 = PMCID in Endnote exports (e.g. "PMC4254958")
                pmcid_val = val.strip()
                if pmcid_val.startswith("PMC") or pmcid_val.isdigit():
                    current["pmcid_ris"] = pmcid_val
            elif tag in ("TI", "T1"):
                current["title"] = val
            elif tag == "AB":
                current["abstract"] = val
                current["_last_key"] = "abstract"
            elif tag == "PY":
                # PY can be "2026" or "2026/01/01"
                yr = val.split("/")[0].strip()
                if yr.isdigit():
                    current["year"] = int(yr)
            elif tag == "DO":
                current["doi"] = val
            elif tag in ("JO", "JF", "T2"):
                if not current.get("journal"):
                    current["journal"] = val
            elif tag == "VL":
                current["volume"] = val
            elif tag == "IS":
                current["issue"] = val
            elif tag == "SP":
                current["start_page"] = val
            elif tag == "EP":
                current["end_page"] = val
            elif tag == "SN":
                current["issn"] = val

    # Build pages string from start + end
    for rec in records:
        sp = rec.pop("start_page", "")
        ep = rec.pop("end_page", "")
        if sp and ep:
            rec["pages"] = f"{sp}-{ep}"
        elif sp:
            rec["pages"] = sp
        rec.pop("_last_key", None)
        rec.pop("type_tag", None)

    return records


# ── Vault index (dedup) ────────────────────────────────────────────────────────

def load_vault_index():
    """Return set of existing PMIDs and set of DOIs in the vault."""
    pmids = set()
    dois = set()
    for f in VAULT_DIR.glob("*.md"):
        if f.name.startswith("_"):
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        # Quick regex scan; don't need full YAML parse for just dedup
        m = re.search(r'^pmid:\s*([0-9]+)', text, re.MULTILINE)
        if m:
            pmids.add(m.group(1).strip())
        m = re.search(r'^doi:\s*(.+)', text, re.MULTILINE)
        if m:
            dois.add(m.group(1).strip().lower())
    return pmids, dois


# ── NCBI API ───────────────────────────────────────────────────────────────────

# Full-text lookups that FAILED (timeout, 5xx, dropped connection) for the paper
# being processed, as opposed to lookups that answered "nothing there". add_paper
# resets this per paper and reports it, so "Europe PMC was down" is never
# logged as "no full text". A paper written abstract-only after a failed lookup
# needs no special status: the nightly upgrade-stubs.py Phase 1 re-checks every
# abstract-only stub.
LOOKUP_FAILURES = []
LOOKUP_FAILED_PMIDS = []     # papers written abstract-only after a failed lookup
RETRY_WAITS = (2, 6)          # seconds before the 2nd and 3rd attempt


def http_get_retry(url, timeout=30, label="HTTP", track=False):
    """GET with retry and backoff. Returns decoded text, or None.

    Retries timeouts, dropped connections, 5xx, and a server that is busy or
    blocks us (401, 403, 407, 408, 429). Any other 4xx (404 = the server answered
    "not here") returns None at once and is not a failure. A read
    timeout raises a bare TimeoutError, not URLError, so catch OSError (parent
    of both) plus HTTPException (IncompleteRead and friends). With track=True a
    final failure is recorded in LOOKUP_FAILURES."""
    last = None
    for attempt in range(len(RETRY_WAITS) + 1):
        time.sleep(RATE_LIMIT_DELAY)
        try:
            with urlopen(url, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except HTTPError as e:
            if e.code < 500 and e.code not in (401, 403, 407, 408, 429):
                log(f"  {label}: HTTP {e.code}")
                return None
            last = f"HTTP {e.code}"
        except (OSError, HTTPException) as e:
            last = f"{type(e).__name__}: {e}"
        if attempt < len(RETRY_WAITS):
            log(f"  {label}: {last}; retrying in {RETRY_WAITS[attempt]}s")
            time.sleep(RETRY_WAITS[attempt])
    log(f"  {label}: LOOKUP FAILED after {len(RETRY_WAITS) + 1} attempts ({last})")
    if track:
        LOOKUP_FAILURES.append(label)
    return None


def ncbi_get(endpoint, params, track=False):
    url = f"{NCBI_BASE}/{endpoint}?{urlencode(params)}"
    return http_get_retry(url, timeout=30, label=f"NCBI {endpoint.split('.')[0]}",
                          track=track)


def fetch_pubmed(pmid):
    """Fetch and parse PubMed XML for a single PMID. Returns dict or None."""
    data = ncbi_get("efetch.fcgi", {"db": "pubmed", "id": pmid, "retmode": "xml"})
    if not data:
        return None
    try:
        root = ET.fromstring(data)
        article = root.find(".//PubmedArticle")
        return parse_article(article) if article is not None else None
    except ET.ParseError as e:
        log(f"  XML parse error (PubMed): {e}")
        return None


def esearch_doi_to_pmid(doi):
    """Resolve a DOI to a PMID via NCBI esearch. Returns PMID string or None."""
    data = ncbi_get("esearch.fcgi", {"db": "pubmed", "term": f"{doi}[doi]"})
    if not data:
        return None
    try:
        root = ET.fromstring(data)
        ids = [el.text for el in root.findall(".//IdList/Id") if el.text]
        return ids[0] if ids else None
    except ET.ParseError as e:
        log(f"  XML parse error (esearch): {e}")
        return None


def resolve_to_pmid(raw):
    """Normalize a positional arg to a numeric PMID.

    Accepts: bare PMID, PubMed URL, doi.org URL, or bare DOI. Returns PMID
    string on success; None (with a logged reason) on failure. Without this
    guard, efetch silently returns PMID 10 (an unrelated 1975 paper) for
    non-numeric input, creating bogus stub files in the vault.
    """
    raw = raw.strip().rstrip("/")
    if not raw:
        return None
    if raw.isdigit():
        return raw
    m = re.match(r'https?://(?:www\.)?pubmed\.ncbi\.nlm\.nih\.gov/(\d+)', raw)
    if m:
        return m.group(1)
    m = re.match(r'(?:https?://(?:dx\.)?doi\.org/|doi:\s*)(10\.\d+/\S+)$', raw, re.IGNORECASE)
    doi = m.group(1) if m else (raw if re.match(r'^10\.\d+/\S+$', raw) else None)
    if doi:
        log(f"  Resolving DOI via esearch: {doi}")
        pmid = esearch_doi_to_pmid(doi)
        if pmid:
            log(f"    → PMID {pmid}")
            return pmid
        log(f"    DOI not found in PubMed (may be a preprint; try --biorxiv)")
        return None
    log(f"  Not a recognized identifier (expected PMID, PubMed URL, or DOI): {raw}")
    return None


# ── PMC full text ──────────────────────────────────────────────────────────────

def fetch_pmc_text(pmcid):
    """Fetch PMC full text as markdown. Returns string or None."""
    pmcid_num = re.sub(r'^PMC', '', str(pmcid))
    log(f"  Fetching PMC full text: PMC{pmcid_num}")
    data = ncbi_get("efetch.fcgi", {
        "db": "pmc", "id": pmcid_num, "retmode": "xml",
    }, track=True)
    return _article(data, "NCBI efetch")


def _article(data, server):
    """An answer as Markdown, or None. Anything that is not an article (an error
    page, an empty reply) is a failed lookup, not "there is no full text"."""
    if data is None:
        return None
    try:
        return jats_to_markdown(article_root(data))
    except ValueError as e:
        log(f"  {server}: {e}")
        LOOKUP_FAILURES.append(server)
        return None


# ── Europe PMC full text ─────────────────────────────────────────────────────
#
# EPMC's real value is PMCID *discovery*: its link table sometimes surfaces a
# PMCID that PubMed's ArticleIdList hasn't linked yet. We then fetch the text via
# NCBI efetch db=pmc, which is more capable than EPMC's own fullTextXML (verified:
# papers 404 on EPMC fullTextXML but return full JATS from NCBI).

def fetch_epmc_pmcid(pmid):
    """Query Europe PMC for a PMCID linked to a PMID. Returns 'PMC…' or None."""
    if not pmid:
        return None
    url = f"{EPMC_BASE}/search?query=ext_id:{pmid}+src:med&resultType=core&format=json"
    raw = http_get_retry(url, timeout=30, label="EPMC search", track=True)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        log(f"  EPMC search: bad JSON ({e})")
        LOOKUP_FAILURES.append("EPMC search")
        return None
    results = (data.get("resultList") or {}).get("result") or []
    if not results:
        return None
    rec = results[0]
    if rec.get("inEPMC") == "Y" or rec.get("pmcid"):
        return rec.get("pmcid")
    return None


def fetch_epmc_fulltext(pmcid):
    """Backup: Europe PMC's own OA fullTextXML by PMCID. Returns markdown or None."""
    pmcid_norm = pmcid if str(pmcid).startswith("PMC") else f"PMC{pmcid}"
    data = http_get_retry(f"{EPMC_BASE}/{pmcid_norm}/fullTextXML", timeout=60,
                          label="EPMC fullTextXML", track=True)
    return _article(data, "EPMC fullTextXML")


def fetch_best_jats(pmid, known_pmcid=None):
    """Resolve the best JATS full text. PMCID from the caller (PubMed) or EPMC's
    link table; text via NCBI efetch db=pmc, with EPMC fullTextXML as backup.
    Returns (markdown, source, pmcid) with source 'pmcid' or 'epmc', or
    (None, None, pmcid) when no real body is available."""
    pmcid, src = known_pmcid, "pmcid"
    if not pmcid:
        epmc_pmcid = fetch_epmc_pmcid(pmid)
        if epmc_pmcid:
            pmcid, src = epmc_pmcid, "epmc"   # EPMC earned the discovery
    if not pmcid:
        return None, None, None
    pmc_text = fetch_pmc_text(pmcid)
    if is_full_text(pmc_text):
        return pmc_text, src, pmcid
    epmc_text = fetch_epmc_fulltext(pmcid)
    if is_full_text(epmc_text):
        return epmc_text, "epmc", pmcid
    return None, None, pmcid


# ── BioRxiv / MedRxiv API ─────────────────────────────────────────────────────

def parse_biorxiv_input(raw):
    """Extract DOI and server (biorxiv/medrxiv) from a URL or bare DOI string."""
    raw = raw.strip().rstrip("/")
    # URL form: https://www.biorxiv.org/content/10.1234/2026.01.01.123456v1
    # or:       https://www.medrxiv.org/content/10.1234/...
    m = re.match(
        r'https?://(?:www\.)?(biorxiv|medrxiv)\.org/content/(10\.\d+/[\d.]+?)(?:v\d+)?(?:\.full)?$',
        raw)
    if m:
        return m.group(2), m.group(1)
    # doi.org URL: https://doi.org/10.1101/2025.02.09.637334
    m = re.match(r'https?://doi\.org/(10\.\d+/[\d.]+?)$', raw)
    if m:
        return m.group(1), "biorxiv"   # server will be auto-detected by API
    # Bare DOI: 10.64898/2026.03.16.711480
    m = re.match(r'^(10\.\d+/[\d.]+)$', raw)
    if m:
        return m.group(1), "biorxiv"   # default to biorxiv; API will 404 if wrong
    return None, None


def _abbreviate_author_name(name):
    """'Alex B. Sample' → 'A. B. Sample'; 'Mei-Ling Sample' → 'M.-L. Sample'.

    Matches the format produced by the JSON API parser so downstream output
    is consistent regardless of source.
    """
    parts = name.strip().split()
    if len(parts) < 2:
        return name
    last = parts[-1]
    out = []
    for p in parts[:-1]:
        p = p.rstrip(".")
        if not p:
            continue
        if "-" in p:
            subs = [s for s in p.split("-") if s]
            out.append("-".join(s[0].upper() + "." for s in subs))
        else:
            out.append(p[0].upper() + ".")
    return " ".join(out + [last])


def _meta_all(html, name):
    """Return all <meta name="..." content="..."> values (order preserved)."""
    return re.findall(
        rf'<meta\s+name="{re.escape(name)}"\s+content="([^"]*)"',
        html, flags=re.IGNORECASE,
    )


def _curl_get(url, timeout=30):
    """Fetch a URL via curl (used to bypass Cloudflare TLS fingerprinting
    on www.biorxiv.org, which rejects Python urllib regardless of headers).

    Returns decoded text on success, None on failure.
    """
    import subprocess
    try:
        r = subprocess.run(
            [
                "curl", "-sSL", "--fail",
                "-A", "Mozilla/5.0 (compatible; ai-literature-os/1.0)",
                "--max-time", str(timeout),
                url,
            ],
            capture_output=True, text=True, timeout=timeout + 5,
        )
        if r.returncode != 0:
            log(f"  curl error ({r.returncode}): {r.stderr.strip()[:200]}")
            return None
        return r.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        log(f"  curl exception: {e}")
        return None


def fetch_biorxiv_metadata_html(doi, server="biorxiv"):
    """Scrape metadata from the BioRxiv/MedRxiv HTML page's citation meta tags.

    Used as a fallback when the JSON API at api.biorxiv.org returns
    "Not available at this time"; this has been broken for many papers
    (including all 10.64898/* DOIs) since at least early 2026.

    Returns the same dict shape as fetch_biorxiv_metadata, including a
    jatsxml URL constructed from the DOI suffix and publication date.
    """
    url = f"https://www.{server}.org/content/{doi}v1"
    log(f"  Scraping {server} HTML: {url}")
    html = _curl_get(url)
    if html is None:
        return None

    title = (_meta_all(html, "citation_title") or [""])[0]
    if not title:
        log(f"  No citation_title in HTML — page may be a 404 or non-paper")
        return None

    raw_authors = _meta_all(html, "citation_author")
    authors = [_abbreviate_author_name(a) for a in raw_authors if a.strip()]

    # Real deposit date: parse from citation_pdf_url (the 'early/YYYY/MM/DD'
    # path). citation_publication_date is unreliable; BioRxiv sometimes
    # returns a YYYY-01-01 placeholder for newly deposited papers.
    pdf_url = (_meta_all(html, "citation_pdf_url") or [""])[0]
    pdf_date = ""
    pdf_date_m = re.search(r'/early/(\d{4})/(\d{2})/(\d{2})/', pdf_url)
    if pdf_date_m:
        pdf_date = f"{pdf_date_m.group(1)}-{pdf_date_m.group(2)}-{pdf_date_m.group(3)}"
    pub_date = (_meta_all(html, "citation_publication_date") or [""])[0]
    # Prefer the PDF URL date; fall back to the citation_publication_date
    # (convert "YYYY/MM/DD" → "YYYY-MM-DD" for consistency with the API path).
    date_str = pdf_date or (pub_date.replace("/", "-") if pub_date else "")
    year = None
    if date_str:
        yr = date_str.split("-")[0]
        if yr.isdigit():
            year = int(yr)

    journal = (_meta_all(html, "citation_journal_title") or [server.capitalize()])[0]
    page_doi = (_meta_all(html, "citation_doi") or [doi])[0]

    # Abstract: BioRxiv puts it in <meta name="DC.Description" content="...">
    dc_desc = _meta_all(html, "DC.Description")
    abstract = dc_desc[0] if dc_desc else ""

    # Optional PMID (populated by BioRxiv once PubMed indexes the preprint)
    pmids = _meta_all(html, "citation_pmid")
    pmid = pmids[0] if pmids else None

    # Category: BioRxiv uses "citation_section" like "New Results"; this
    # isn't the biology category, but it's the best proxy the HTML exposes.
    section = (_meta_all(html, "citation_section") or [""])[0]

    # Construct JATS XML URL from DOI suffix + deposit-date path.
    # DOI "10.64898/2026.03.31.715667" → slug "2026.03.31.715667"
    # date "2026-04-03" → path "2026/04/03"
    slug = doi.split("/", 1)[-1] if "/" in doi else doi
    jatsxml = ""
    if date_str:
        dp = date_str.replace("-", "/")
        jatsxml = f"https://www.{server}.org/content/early/{dp}/{slug}.source.xml"

    art = {
        "title":    title.rstrip("."),
        "authors":  authors,
        "year":     year,
        "journal":  journal or server.capitalize(),
        "doi":      page_doi,
        "abstract": abstract,
        "category": section,
        "server":   server,
        "jatsxml":  jatsxml,
        "version":  "1",
        "date":     date_str,
        "pmid":     pmid,
    }
    return art


def _biorxiv_api_dead(data):
    """Detect the common 'API down' response shapes from api.biorxiv.org.

    The API has been returning {"messages": [{"status": "Not available at this
    time"}]} for many papers since early 2026. Some error shapes put the
    string at the top level.
    """
    if not isinstance(data, dict):
        return False
    msgs = data.get("messages", [])
    if isinstance(msgs, list) and msgs:
        status = (msgs[0] or {}).get("status", "") if isinstance(msgs[0], dict) else ""
        if isinstance(status, str) and "not available" in status.lower():
            return True
    if isinstance(data.get("status"), str) and "not available" in data["status"].lower():
        return True
    return False


def fetch_biorxiv_metadata(doi, server="biorxiv"):
    """Fetch metadata from the BioRxiv/MedRxiv content API, with HTML fallback.

    The JSON API at api.biorxiv.org has been returning "Not available at
    this time" for many papers since early 2026 (including all 10.64898/*
    DOIs). When that happens, or when the API collection is empty, fall
    back to scraping citation meta tags from the paper's HTML page.
    """
    url = f"{BIORXIV_API}/{server}/{doi}"
    log(f"  Fetching {server} API: {doi}")
    try:
        with urlopen(url, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
    except (OSError, HTTPException, json.JSONDecodeError) as e:
        log(f"  {server} API error: {e}")
        # If server was guessed as biorxiv, try medrxiv
        if server == "biorxiv":
            log(f"  Retrying as medrxiv...")
            alt = fetch_biorxiv_metadata(doi, server="medrxiv")
            if alt:
                return alt
        # Last resort: HTML scrape on the original server
        log(f"  Falling back to HTML scrape for {server}")
        return fetch_biorxiv_metadata_html(doi, server)

    if _biorxiv_api_dead(data):
        log(f"  {server} API returned 'Not available at this time' — scraping HTML")
        html_art = fetch_biorxiv_metadata_html(doi, server)
        if html_art:
            return html_art
        if server == "biorxiv":
            log(f"  HTML scrape failed on biorxiv, trying medrxiv...")
            return fetch_biorxiv_metadata(doi, server="medrxiv")
        return None

    collection = data.get("collection", [])
    if not collection:
        if server == "biorxiv":
            log(f"  Not found on biorxiv, trying medrxiv...")
            alt = fetch_biorxiv_metadata(doi, server="medrxiv")
            if alt:
                return alt
        log(f"  No results from {server} API — falling back to HTML scrape")
        return fetch_biorxiv_metadata_html(doi, server)

    rec = collection[0]

    # Parse authors: "Shi, T.; Kim, S." → ["T. Shi", "S. Kim"]
    authors = []
    for auth_str in rec.get("authors", "").split(";"):
        auth_str = auth_str.strip().rstrip(".")
        if not auth_str:
            continue
        parts = [p.strip() for p in auth_str.split(",", 1)]
        if len(parts) == 2 and parts[1]:
            # "Last, F." → "F. Last"
            fore = parts[1].strip().rstrip(".")
            if fore and fore[-1].isalpha() and (len(fore) <= 2 or fore[-2] == " "):
                fore += "."
            authors.append(f"{fore} {parts[0]}")
        else:
            authors.append(parts[0])

    # Parse date → year
    date_str = rec.get("date", "")
    year = None
    if date_str:
        yr = date_str.split("-")[0]
        if yr.isdigit():
            year = int(yr)

    art = {
        "title":    rec.get("title", "").rstrip("."),
        "authors":  authors,
        "year":     year,
        "journal":  rec.get("server", server).capitalize(),
        "doi":      rec.get("doi", doi),
        "abstract": rec.get("abstract", ""),
        "category": rec.get("category", ""),
        "server":   rec.get("server", server),
        "jatsxml":  rec.get("jatsxml", ""),
        "version":  rec.get("version", "1"),
        "date":     date_str,
    }
    return art


def fix_biorxiv_jatsxml_url(url):
    """Fix the double-slash bug in BioRxiv API's jatsxml URLs.

    The API returns URLs like:
      https://www.biorxiv.org/content/early/2026/03/18//2026.03.16.711480.source.xml
    The correct URL removes the double-slash:
      https://www.biorxiv.org/content/early/2026/03/18/2026.03.16.711480.source.xml
    """
    return re.sub(r'(?<!:)//', '/', url)


def fetch_biorxiv_jats(art):
    """Fetch JATS XML full text from BioRxiv. Returns markdown string or None."""
    jatsxml_url = art.get("jatsxml", "")
    if not jatsxml_url:
        # Construct from DOI and date
        doi = art.get("doi", "")
        date_str = art.get("date", "")
        server = art.get("server", "biorxiv")
        if doi and date_str:
            # DOI like "10.64898/2026.03.16.711480" → slug "2026.03.16.711480"
            slug = doi.split("/", 1)[-1] if "/" in doi else doi
            date_path = date_str.replace("-", "/")
            jatsxml_url = f"https://www.{server}.org/content/early/{date_path}/{slug}.source.xml"

    if not jatsxml_url:
        log(f"  No JATS XML URL available")
        return None

    jatsxml_url = fix_biorxiv_jatsxml_url(jatsxml_url)
    log(f"  Fetching JATS XML: {jatsxml_url}")

    # Use curl; www.biorxiv.org sits behind Cloudflare, which blocks
    # Python urllib via TLS fingerprinting regardless of User-Agent.
    data = _curl_get(jatsxml_url, timeout=60)
    if data is None:
        return None

    try:
        root = ET.fromstring(data)
        md = jats_to_markdown(root)
        if not is_full_text(md):
            log("  JATS XML has no text beyond the abstract")
            return None
        log(f"  JATS XML parsed: {len(md)} chars")
        return md
    except ET.ParseError as e:
        log(f"  JATS XML parse error: {e}")
        return None


def add_biorxiv_paper(raw_input, vault_pmids, vault_dois, dry_run=False):
    """Fetch and add a BioRxiv/MedRxiv preprint. Returns 'added', 'skipped', or 'failed'."""
    doi, server = parse_biorxiv_input(raw_input)
    if not doi:
        log(f"  Could not parse BioRxiv DOI from: {raw_input}")
        return "failed"

    # Dedup by DOI. An existing abstract-only stub (JATS fetch failed at intake,
    # e.g. a bioRxiv 429) is upgraded in place instead of skipped;
    # nothing else re-fetches JATS for a preprint that is already in the vault.
    if doi.lower() in vault_dois:
        existing = find_vault_file_by_doi(doi)
        if existing is None or not _is_abstract_only_stub(existing):
            log(f"  DOI {doi} already in vault; skipping")
            return "skipped"
        log(f"  DOI {doi} already in vault as an abstract-only stub; trying a JATS upgrade")
        art = fetch_biorxiv_metadata(doi, server)
        if not art:
            log(f"  Failed to fetch metadata for {doi}")
            return "failed"
        jats_md = fetch_biorxiv_jats(art)
        if not jats_md:
            log(f"  No JATS full text available yet for {doi}; stub left as is")
            return "skipped"
        if dry_run:
            log(f"  [DRY RUN] Would upgrade {existing.name} -> biorxiv full text ({len(jats_md)} chars)")
            return "upgraded"
        result = _upgrade_stub_in_place(existing, jats_md, "biorxiv", abstract=lambda: art.get("abstract"))
        if result == "upgraded":
            log(f"  Upgraded {existing.name} -> biorxiv full text")
        return result

    # Fetch metadata from API
    art = fetch_biorxiv_metadata(doi, server)
    if not art:
        log(f"  Failed to fetch metadata for {doi}")
        return "failed"

    log(f"  Found: {art.get('title', '')[:65]}")

    # Fetch JATS XML full text
    jats_md = fetch_biorxiv_jats(art)

    # Build vault content
    fm = {}
    # Most preprints have no PMID, but PubMed does start indexing some
    # BioRxiv records; use citation_pmid from the HTML scrape path if present.
    fm["pmid"]    = art.get("pmid")
    fm["pmcid"]   = None
    fm["title"]   = art.get("title", "")
    fm["authors"] = art.get("authors", [])
    fm["year"]    = art.get("year")
    fm["journal"] = art.get("journal", "BioRxiv")
    fm["volume"]  = None
    fm["issue"]   = None
    fm["pages"]   = None
    fm["doi"]     = art.get("doi", doi)
    fm["type"]    = "preprint"
    fm["lab"]     = None

    if jats_md:
        fm["full_text"]         = True
        fm["enrichment_status"] = "biorxiv"
    else:
        fm["full_text"]         = False
        fm["enrichment_status"] = "abstract-only"

    fm["status"]    = "preprint"
    fm["subtopics"] = [art["category"]] if art.get("category") else []
    fm["key_findings"] = key_findings_from_abstract(art.get("abstract", ""))
    fm["related_papers"] = []

    # Build body
    if jats_md:
        body = "\n" + jats_md + "\n"
    elif art.get("abstract"):
        body = f"\n## Abstract\n\n{art['abstract']}\n"
    else:
        body = "\n"

    content = write_frontmatter(fm, body)

    # Generate filename
    outpath = _free_path(make_filename(art), "preprint")
    filename = outpath.name

    status_label = "full-text" if jats_md else "abstract-only"
    log(f"  → {filename} [preprint, {status_label}]")

    if dry_run:
        log(f"  [DRY RUN] Would write {len(content)} chars")
        return "added"

    _create_note(outpath, content)
    _record_added(fm.get("pmid"), doi, outpath)

    # Update index
    vault_dois.add(doi.lower())

    return "added"


# ── Publisher HTML full text (manual one-off) ─────────────────────────────────
#
# Formalizes the verified recipe for pulling clean full text from an openly-
# readable publisher HTML page when PMC/EPMC have nothing yet (e.g. a brand-new
# OA paper). This is a MANUAL, human-in-the-loop tier; never run in automation.
# The result is stamped enrichment_status: publisher-html, which ranks below JATS
# (so the nightly upgrade-stubs.py Phase 3 still ratchets it up to PMC/EPMC when
# that appears) and above PDF (so a later PDF upload never overwrites it).

DEFAULT_HTML_SELECTOR = "div.c-article-body"   # Springer Nature article pages
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HTML_DROP_CLASSES = [
    "c-article-recommendations", "app-explore-related-subjects",
    "eds-c-footer__container",
]
HTML_DROP_SECTION_TITLES = {
    "author information", "ethics declarations", "rights and permissions",
    "about this article", "supplementary information", "additional information",
}
PAYWALL_MARKERS = [
    "access through your institution", "get access", "purchase pdf",
    "buy article", "sign in to", "subscribe to", "just a moment",
    "enable javascript", "captcha", "403 forbidden", "page not found",
    "we apologize for the inconvenience",
]


def _curl_get_html(url, timeout=45):
    """Fetch a publisher HTML page with a browser UA + compression (mirrors the
    verified manual recipe). No --fail, so paywall/error pages are returned for
    the quality gate to reject. Returns HTML text or None."""
    import subprocess
    try:
        r = subprocess.run(
            ["curl", "-sL", "--compressed", "-A", BROWSER_UA,
             "--max-time", str(timeout), url],
            capture_output=True, text=True, timeout=timeout + 5,
        )
        if r.returncode != 0:
            log(f"  curl error ({r.returncode}): {r.stderr.strip()[:200]}")
            return None
        return r.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        log(f"  curl exception: {e}")
        return None


def _pandoc_html_to_md(html_fragment):
    """Convert an HTML fragment to GFM markdown via pandoc. Returns md or None."""
    import subprocess
    try:
        r = subprocess.run(
            ["pandoc", "-f", "html", "-t", "gfm-raw_html", "--wrap=none"],
            input=html_fragment, capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            log(f"  pandoc error ({r.returncode}): {r.stderr.strip()[:200]}")
            return None
        return r.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        log(f"  pandoc exception: {e}")
        return None


def extract_publisher_html(html, selector=DEFAULT_HTML_SELECTOR):
    """Extract clean markdown from a publisher full-text HTML page.

    Verified Springer Nature recipe: select div.c-article-body, drop recommendation/
    related/footer cruft + metadata sections, unwrap <a> tags to plain text (kills
    tooltip-laden reference links), then pandoc HTML -> GFM. Returns markdown, or
    None if the selector matched nothing (wrong DOM / not this publisher).
    """
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    container = soup.select_one(selector)
    if container is None:
        return None

    for cls in HTML_DROP_CLASSES:
        for el in container.select(f".{cls}"):
            el.decompose()

    # Drop metadata sections by heading text (Springer wraps each in <section>)
    for sec in container.find_all("section"):
        heading = sec.find(["h2", "h3"])
        if heading and heading.get_text(strip=True).lower() in HTML_DROP_SECTION_TITLES:
            sec.decompose()

    # Unwrap all <a> to their text; removes reference tooltips/links cleanly
    for a in container.find_all("a"):
        a.replace_with(a.get_text())

    return _pandoc_html_to_md(str(container))


def _html_quality_ok(md, existing_body_words=None):
    """Garble / paywall gate. Returns (ok: bool, reason: str). Conservative:
    refuses to commit a paywall stub, JS-error shell, or a too-short extraction."""
    if not md:
        return False, "empty extraction"
    words = len(md.split())
    headings = len(re.findall(r'(?m)^#{1,6}\s', md))
    if len(md) < 8000 or words < 1000:
        return False, f"too short ({words} words / {len(md)} chars; need >=1000 words)"
    if headings < 2:
        return False, f"too few section headings ({headings})"
    low = md.lower()
    for marker in PAYWALL_MARKERS:
        if marker in low:
            return False, f"paywall/error marker present: {marker!r}"
    if existing_body_words is not None and words < 3 * existing_body_words:
        return False, (f"not substantially longer than existing body "
                       f"({words} words vs 3x{existing_body_words})")
    return True, f"ok ({words} words, {headings} headings)"


# The page is untrusted input: values read from its meta tags are checked
# before they reach a file name, the frontmatter or the choice of note to replace.
_HTML_DOI_RE = re.compile(r'^10\.\d{4,9}/\S+$')
_HTML_PMID_RE = re.compile(r'^\d{1,9}$')


def _valid_doi(v):
    """A DOI-shaped string, or None."""
    s = _one_line(v or "").rstrip(".") if v else ""
    return s if _HTML_DOI_RE.match(s) else None


def _doi_from_html_or_url(html, url):
    """Best-effort DOI from citation meta tags, then the URL."""
    for name in ("citation_doi", "DC.Identifier", "dc.identifier", "prism.doi"):
        for v in _meta_all(html, name):
            m = re.search(r'(10\.\d{4,9}/\S+)', v)
            if m and _valid_doi(m.group(1)):
                return _valid_doi(m.group(1))
    m = re.search(r'(10\.\d{4,9}/[^\s?#"]+)', url)
    return _valid_doi(m.group(1)) if m else None


def _art_from_html_meta(html, doi):
    """Build a minimal article dict from citation meta tags (fallback when the
    DOI has no PubMed record yet; common for brand-new OA papers)."""
    title = _one_line((_meta_all(html, "citation_title") or [""])[0])
    authors = [_abbreviate_author_name(_one_line(a)) for a in _meta_all(html, "citation_author")
               if _one_line(a)]
    journal = _one_line((_meta_all(html, "citation_journal_title") or [""])[0])
    date = _one_line((_meta_all(html, "citation_publication_date")
                      or _meta_all(html, "citation_online_date") or [""])[0])
    m = re.match(r'(\d{4})(?:$|[-/])', date)
    year = int(m.group(1)) if m else None
    abstract = _one_line((_meta_all(html, "DC.Description") or _meta_all(html, "citation_abstract") or [""])[0])
    pmid = _one_line((_meta_all(html, "citation_pmid") or [""])[0])
    return {
        "pmid": pmid if _HTML_PMID_RE.match(pmid) else None,
        "title": title.rstrip("."), "authors": authors,
        "journal": journal, "year": year, "doi": _valid_doi(doi), "abstract": abstract,
        "mesh_terms": [],
    }


def find_vault_file_by_doi(doi):
    """Return the vault .md Path whose frontmatter `doi:` matches, or None.

    Only the frontmatter block is searched: a body or reference list holds
    other papers' DOIs."""
    if not doi:
        return None
    doi_l = doi.strip().lower()
    for f in VAULT_DIR.glob("*.md"):
        if f.name.startswith("_"):
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        fm = re.match(r'^---\n(.*?)\n---', text, re.DOTALL)
        m = re.search(r'^doi:\s*(.+)', fm.group(1), re.MULTILINE) if fm else None
        if m and m.group(1).strip().strip('"').strip("'").lower() == doi_l:
            return f
    return None


def _norm_title(t):
    """Lower case, punctuation and runs of whitespace collapsed to one space."""
    return " ".join(re.sub(r'[\W_]+', " ", _one_line(t or "").lower()).split())


def _note_title(fm_inner):
    try:
        import yaml
        return str((yaml.safe_load(fm_inner) or {}).get("title") or "")
    except Exception:
        m = re.search(r'^title:\s*(.*)$', fm_inner, re.MULTILINE)
        return m.group(1).strip().strip('"\'') if m else ""


def _inferred_doi_confirmed(doi, url, html, fm_inner):
    """A DOI read from the page may replace an existing note only if the DOI is
    also in the URL the user passed, or the page title matches the note's."""
    from urllib.parse import unquote
    if doi.lower() in unquote(url).lower():
        return True
    page_title = (_meta_all(html, "citation_title") or [""])[0]
    if not page_title:
        m = re.search(r'<title[^>]*>(.*?)</title>', html, re.IGNORECASE | re.DOTALL)
        page_title = m.group(1) if m else ""
    a, b = _norm_title(page_title), _norm_title(_note_title(fm_inner))
    return bool(a) and a == b


def _is_abstract_only_stub(path):
    """True when the vault file's frontmatter says enrichment_status: abstract-only."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    m = re.match(r'^---\n(.*?)\n---', text, re.DOTALL)
    return bool(m and re.search(r'(?m)^enrichment_status:\s*"?abstract-only"?\s*$', m.group(1)))


def _free_path(filename, suffix):
    """Where to create a new note: `filename`, else name-suffix.md, else
    name-suffix-2.md, -3, ... Never the path of an existing file."""
    first = VAULT_DIR / filename
    path, n = first, 1
    while os.path.lexists(path):
        path = first.with_name(f"{first.stem}-{suffix}{f'-{n}' if n > 1 else ''}.md")
        n += 1
    return path


def _same_title(a, b):
    """Whether two titles are the same apart from markup, case and a subtitle.
    "Correction: ..." is not the title of the paper it corrects."""
    if notice_kind(a) != notice_kind(b):
        return False
    a, b = (re.sub(r"[\W_]+", "", (t or "").lower()) for t in (a, b))
    short, long = sorted((a, b), key=len)
    return len(short) >= 15 and (short in long or share_found(short, text_runs(long)) >= 0.8)


def resolve_ris(rec):
    """The PMID of a RIS record, or None with the reason in the log. A number in
    the file counts only if PubMed's title for it is the record's title: any
    database's accession number can look like a PMID."""
    name = rec.get("title") or rec.get("doi") or "(no title)"
    pmid, doi = rec.get("pmid"), re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", rec.get("doi", "").strip(), flags=re.I)
    if pmid and rec.get("pmid_is_explicit") and not rec.get("title") and not doi:
        return pmid   # labelled as a PMID, and nothing to check it against
    if pmid:
        art = fetch_pubmed(pmid)
        if art and (_same_title(art.get("title"), rec.get("title"))
                    or doi and (art.get("doi") or "").lower() == doi.lower()):
            return pmid
        log(f"  {name[:70]}: {pmid} is not this paper's PMID"
            + (f" (PubMed: {art.get('title', '')[:60]!r})" if art else " (no record came back from PubMed)"))
    if doi:
        return resolve_to_pmid(doi)
    if not pmid:
        log(f"  {name[:70]}: no PMID and no DOI")
    return None


def _upgrade_stub_in_place(existing, body_md, status_label, pmcid=None, abstract=None):
    """Replace an abstract-only stub's body with full text, preserving every other
    frontmatter field. `abstract` is a function that returns what the stub was
    made from. Returns 'upgraded', 'skipped' or 'failed'."""
    existing_text = existing.read_text(encoding="utf-8")
    m = re.match(r'^---\n(.*?)\n---\n?(.*)$', existing_text, re.DOTALL)
    if not m:
        log(f"  {existing.name} has no frontmatter; refusing to overwrite")
        return "skipped"
    fm_inner = m.group(1)
    if len(body_md.split()) < 200:
        log(f"  Full text too short ({len(body_md.split())} words); not writing")
        return "skipped"
    if not keeps_content(m.group(2), body_md, existing.name, log, more=abstract):
        return "skipped"
    new_inner = _set_fm_field(fm_inner, "full_text", "true")
    new_inner = _set_fm_field(new_inner, "enrichment_status", status_label)
    if pmcid:
        new_inner = _set_fm_field(new_inner, "pmcid", pmcid)
    try:
        _replace_body(existing, "---\n" + new_inner + "\n---\n\n" + body_md.strip() + "\n", log)
    except NoteNotWritten as e:
        log(f"  ERROR: {e}")
        return "failed"
    return "upgraded"


def _set_fm_field(fm_inner, key, value):
    """Set `key: value` in a frontmatter inner block (no --- fences). Replaces an
    existing line or appends. `value` is written verbatim."""
    pat = re.compile(rf'(?m)^{re.escape(key)}:\s*.*$')
    line = f"{key}: {value}"
    if pat.search(fm_inner):
        return pat.sub(line, fm_inner, count=1)
    return fm_inner.rstrip("\n") + "\n" + line


def add_html_paper(url, doi, selector, vault_pmids, vault_dois, dry_run=False):
    """Manual one-off: ingest publisher full-text HTML as the 'publisher-html' tier.

    Fetch the openly-readable page → extract clean markdown → quality-gate → then
    UPGRADE the matching vault file in place (preserving frontmatter) if the DOI is
    already present, else CREATE a new entry. Returns added/upgraded/skipped/failed.
    """
    log(f"  Fetching publisher HTML: {url}")
    html = _curl_get_html(url)
    if not html:
        log("  Fetch failed")
        return "failed"

    md = extract_publisher_html(html, selector=selector)
    if md is None:
        log(f"  Selector {selector!r} matched nothing; wrong publisher DOM? "
            f"Pass --selector, or fall back to a manual browser Save-As.")
        return "failed"

    doi_given = bool(doi)
    if not doi:
        doi = _doi_from_html_or_url(html, url)
    if not doi:
        log("  No DOI (pass --doi); cannot match/create a vault entry; refusing.")
        return "failed"

    existing = find_vault_file_by_doi(doi)

    # ── Upgrade an existing entry in place (preserve all other frontmatter) ──
    if existing:
        existing_text = existing.read_text(encoding="utf-8")
        m = re.match(r'^---\n(.*?)\n---\n?(.*)$', existing_text, re.DOTALL)
        if not m:
            log(f"  {existing.name} has no frontmatter; refusing to overwrite")
            return "skipped"
        fm_inner, old_body = m.group(1), m.group(2)
        # A DOI read from the page chooses which note is replaced, so it must be
        # confirmed by the URL or the title. --doi is the user's own choice.
        if not doi_given and not _inferred_doi_confirmed(doi, url, html, fm_inner):
            log(f"  DOI {doi} was read from the page and matches {existing.name}, but neither "
                f"the URL nor the page title confirms it; refusing. Re-run with --doi {doi} "
                f"if that note is the intended target.")
            return "skipped"
        # Text only moves up the ladder (fulltext_tier.py). The DOI may have been
        # read from the page itself, so never let a fetched page replace a body
        # that is already publisher-html or JATS.
        from fulltext_tier import fulltext_tier
        cur = {}
        for key in ("enrichment_status", "full_text"):
            fm_match = re.search(rf'^{key}:[ \t]*(.*)$', fm_inner, re.MULTILINE)
            if fm_match:
                cur[key] = fm_match.group(1).strip().strip('"\'')
        if fulltext_tier(cur) >= 2:
            log(f"  {existing.name} already has publisher-html or JATS full text; refusing to overwrite")
            return "skipped"
        ok, reason = _html_quality_ok(md, existing_body_words=len(old_body.split()))
        if not ok:
            log(f"  Quality gate REJECTED: {reason}; not writing")
            return "skipped"
        if not keeps_content(old_body, md, existing.name, log):
            return "skipped"
        if dry_run:
            log(f"  [DRY RUN] Would upgrade {existing.name} -> publisher-html ({reason})")
            return "upgraded"
        new_inner = _set_fm_field(fm_inner, "full_text", "true")
        new_inner = _set_fm_field(new_inner, "enrichment_status", "publisher-html")
        try:
            _replace_body(existing, "---\n" + new_inner + "\n---\n\n" + md + "\n", log)
        except NoteNotWritten as e:
            log(f"  ERROR: {e}")
            return "failed"
        log(f"  Upgraded {existing.name} -> publisher-html ({reason})")
        return "upgraded"

    # ── Create a new entry ──
    ok, reason = _html_quality_ok(md)
    if not ok:
        log(f"  Quality gate REJECTED: {reason}; not writing")
        return "skipped"

    art = None
    pmid = esearch_doi_to_pmid(doi)
    if pmid:
        art = fetch_pubmed(pmid)
    if not art:
        art = _art_from_html_meta(html, doi)

    fm = {
        "pmid": art.get("pmid"), "pmcid": None,
        "title": art.get("title", ""), "authors": art.get("authors", []),
        "year": art.get("year"), "journal": art.get("journal", ""),
        "volume": art.get("volume") or None, "issue": art.get("issue") or None,
        "pages": art.get("pages") or None, "doi": art.get("doi") or doi,
        **status_fields(art), "lab": None,
        "full_text": True, "enrichment_status": "publisher-html",
        "subtopics": art.get("mesh_terms", []) or [],
        "key_findings": key_findings_from_abstract(art.get("abstract", "")),
        "related_papers": [],
    }
    content = write_frontmatter(fm, "\n" + md + "\n")
    pmid_s = str(art.get("pmid") or "")
    outpath = _free_path(make_filename(art), pmid_s if _HTML_PMID_RE.match(pmid_s) else "html")
    if outpath.resolve().parent != VAULT_DIR.resolve():
        log(f"  Output path {outpath} is outside the vault directory; refusing")
        return "failed"

    if dry_run:
        log(f"  [DRY RUN] Would create {outpath.name} [publisher-html] ({reason})")
        return "added"
    _create_note(outpath, content)
    _record_added(art.get("pmid"), doi, outpath)
    vault_dois.add(doi.lower())
    if art.get("pmid"):
        vault_pmids.add(str(art["pmid"]))
    log(f"  → {outpath.name} [publisher-html] ({reason})")
    return "added"


# ── Frontmatter serialization ──────────────────────────────────────────────────

def write_frontmatter(fm, body):
    """Serialize frontmatter dict + body to complete file string."""
    lines = ["---"]
    written = set()
    for key in FIELD_ORDER:
        if key not in fm or fm[key] is None:
            continue
        written.add(key)
        _append_field(lines, key, fm[key])
    for key, val in fm.items():
        if key not in written and val is not None:
            _append_field(lines, key, val)
    lines.append("---")
    return "\n".join(lines) + "\n" + body


# One field writer for every script that rewrites notes: simple values stay
# bare as before, anything else is JSON-quoted (see frontmatter_yaml.py).
from frontmatter_yaml import append_field as _append_field, one_line as _one_line  # noqa: E402
from safe_write import NoteNotWritten, create_note as _create_note, replace_body as _replace_body  # noqa: E402


# ── File generation ────────────────────────────────────────────────────────────

def make_filename(art):
    """Generate vault filename from article metadata.
    Format: LastName-Year-Short_title_slug.md
    """
    authors = art.get("authors", [])
    first_author = ""
    if authors:
        # Last word of first author name is the surname
        first_author = str(authors[0]).split()[-1].rstrip(".")
    year = art.get("year", "")
    title = art.get("title", "")

    # Slug: first 6 meaningful words of title, underscored
    stop = {"a", "an", "the", "of", "in", "for", "and", "or", "is", "to",
            "by", "on", "at", "with", "from", "that", "this", "are"}
    words = [w for w in re.findall(r"[a-zA-Z0-9]+", title)
             if w.lower() not in stop][:6]
    slug = "_".join(words)[:50]  # cap length

    if first_author and year:
        name = f"{first_author}-{year}-{slug}"
    elif first_author:
        name = f"{first_author}-{slug}"
    elif year:
        name = f"{year}-{slug}"
    else:
        name = slug or f"paper-{art.get('pmid', 'unknown')}"

    # Sanitize: keep alphanumeric, hyphens, underscores
    name = re.sub(r'[^\w\-]', '_', name)
    name = re.sub(r'_+', '_', name).strip("_")
    return f"{name}.md"


def key_findings_from_abstract(abstract, n=4):
    """Extract key sentences from abstract for key_findings."""
    abstract = without_labels(abstract)
    if not abstract:
        return []
    sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', abstract)
                 if len(s.strip()) > 40]
    if not sentences:
        return []
    finding_words = {
        "showed", "demonstrated", "found", "identified", "reveal", "required",
        "increased", "decreased", "reduced", "enhanced", "suppressed",
        "activated", "inhibited", "suggest", "indicate", "conclude",
        "significantly", "potently", "robustly", "unexpectedly",
    }
    scored = sorted(range(len(sentences)),
                    key=lambda i: sum(1 for w in sentences[i].lower().split()
                                      if w in finding_words),
                    reverse=True)
    top = sorted(scored[:n])
    return [sentences[i] for i in top]


def make_vault_content(art, fulltext_md=None, fulltext_src=None, ris_abstract=None):
    """Build complete vault file content (frontmatter + body).

    `fulltext_md` is validated JATS markdown (from PMC or Europe PMC) or None;
    `fulltext_src` is the enrichment_status to stamp ('pmcid' or 'epmc').
    """
    fm = {}

    fm["pmid"]    = art.get("pmid")
    fm["pmcid"]   = art.get("pmcid") or None
    fm["title"]   = art.get("title", "")
    fm["authors"] = art.get("authors", [])
    fm["year"]    = art.get("year")
    fm["journal"] = art.get("journal", "")
    fm["volume"]  = art.get("volume") or None
    fm["issue"]   = art.get("issue") or None
    fm["pages"]   = art.get("pages") or None
    fm["doi"]     = art.get("doi") or None
    fm.update(status_fields(art))
    fm["lab"]     = None

    # Determine full_text and enrichment_status. The caller already verified the
    # JATS text has real body sections (beyond Abstract); fall back to abstract-only.
    if is_full_text(fulltext_md):
        fm["full_text"]         = True
        fm["enrichment_status"] = fulltext_src or "pmcid"
    else:
        fulltext_md             = None
        fm["full_text"]         = False
        fm["enrichment_status"] = "abstract-only"

    # Subtopics from MeSH
    mesh = art.get("mesh_terms", [])
    fm["subtopics"] = mesh if mesh else []

    # key_findings from abstract (PubMed abstract takes priority over RIS)
    abstract = art.get("abstract") or ris_abstract or ""
    fm["key_findings"] = key_findings_from_abstract(abstract)
    fm["related_papers"] = []

    # Build body text
    if fulltext_md:
        body = "\n" + fulltext_md + "\n"
    elif abstract:
        body = f"\n## Abstract\n\n{abstract}\n"
    else:
        body = "\n"

    return write_frontmatter(fm, body)


def find_vault_file_by_pmid(pmid):
    for f in sorted(VAULT_DIR.glob("*.md")):
        if not f.name.startswith("_"):
            m = re.match(r'^---\n(.*?)\n---', f.read_text(encoding="utf-8", errors="replace"), re.DOTALL)
            if m and re.search(rf'(?m)^pmid:\s*["\']?{pmid}["\']?\s*$', m.group(1)):
                return f
    return None


def retry_full_text(pmid, existing, dry_run=False):
    """Look again for the full text of a paper that is in the vault as an
    abstract only. Returns 'upgraded', 'skipped' or 'failed'."""
    log(f"  PMID {pmid} is in the vault as an abstract only ({existing.name}); looking for full text again")
    known = re.search(r'(?m)^pmcid:\s*["\']?(PMC\d+)', existing.read_text(encoding="utf-8", errors="replace"))
    LOOKUP_FAILURES.clear()
    text, source, pmcid = fetch_best_jats(pmid, known_pmcid=known.group(1) if known else None)
    if not text:
        if LOOKUP_FAILURES:
            LOOKUP_FAILED_PMIDS.append(pmid)
        log("  Still no full text" + (" (the lookup failed; the nightly job tries again)" if LOOKUP_FAILURES else ""))
        return "skipped"
    if dry_run:
        log(f"  [DRY RUN] Would upgrade {existing.name} -> {source} full text ({len(text)} chars)")
        return "upgraded"
    result = _upgrade_stub_in_place(existing, text, source, pmcid=pmcid,
                                    abstract=lambda: (fetch_pubmed(pmid) or {}).get("abstract"))
    if result == "upgraded":
        log(f"  Upgraded {existing.name} -> {source} full text")
    return result


# ── Per-paper driver ───────────────────────────────────────────────────────────

def add_paper(pmid, vault_pmids, vault_dois, ris_record=None, dry_run=False):
    """Fetch and add a single paper. Returns 'added', 'skipped', or 'failed'."""
    pmid = str(pmid).strip()

    # Dedup check by PMID
    if pmid in vault_pmids:
        existing = find_vault_file_by_pmid(pmid)
        if existing is None or not _is_abstract_only_stub(existing):
            log(f"  PMID {pmid} already in vault — skipping")
            return "skipped"
        return retry_full_text(pmid, existing, dry_run)

    # Fetch PubMed metadata
    log(f"  Fetching PubMed: {pmid}")
    art = fetch_pubmed(pmid)
    if not art:
        log(f"  PubMed fetch failed for PMID {pmid}")
        return "failed"

    art_pmid = art.get("pmid", pmid)
    art_doi  = (art.get("doi") or "").lower()
    art_title = art.get("title", "")[:65]
    log(f"  Found: {art_title}")
    if art.get("retracted"):
        log(f"  WARNING: PMID {art_pmid} IS RETRACTED. {'; '.join(art.get('notices') or [])}")
    elif art.get("notices"):
        log(f"  NOTE: {'; '.join(art['notices'])}")

    # Dedup check by DOI
    if art_doi and art_doi in vault_dois:
        log(f"  DOI {art_doi} already in vault — skipping")
        return "skipped"

    # Resolve best JATS full text: NCBI PMC, with Europe PMC PMCID-discovery +
    # XML backup. Both are the same (top) tier.
    LOOKUP_FAILURES.clear()
    fulltext_md, fulltext_src, found_pmcid = fetch_best_jats(
        art_pmid, known_pmcid=art.get("pmcid"))
    if fulltext_md:
        log(f"  {fulltext_src.upper()} full text: {len(fulltext_md)} chars")
        if found_pmcid and not art.get("pmcid"):
            art["pmcid"] = found_pmcid   # record EPMC-discovered PMCID
    elif LOOKUP_FAILURES:
        LOOKUP_FAILED_PMIDS.append(str(art_pmid))
        log(f"  Full-text LOOKUP FAILED ({', '.join(sorted(set(LOOKUP_FAILURES)))}); "
            f"writing abstract-only for now; NOT confirmed to lack full text. "
            f"The nightly stub upgrade will retry.")
    else:
        log(f"  No PMC/EPMC full text; abstract-only")

    # RIS abstract as fallback
    ris_abstract = (ris_record or {}).get("abstract")

    # Generate filename
    outpath = _free_path(make_filename(art), art_pmid)
    filename = outpath.name

    content = make_vault_content(art, fulltext_md=fulltext_md,
                                 fulltext_src=fulltext_src, ris_abstract=ris_abstract)

    status = fulltext_src or "abstract-only"
    log(f"  → {filename} [{status}]")

    if dry_run:
        log(f"  [DRY RUN] Would write {len(content)} chars")
        return "added"

    _create_note(outpath, content)
    _record_added(art_pmid, art_doi, outpath)

    # Update index so subsequent papers in this batch don't duplicate
    vault_pmids.add(art_pmid)
    if art_doi:
        vault_dois.add(art_doi)

    return "added"


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pmids", nargs="*",
                        help="PMIDs to add directly")
    parser.add_argument("--ris", metavar="FILE",
                        help="RIS file to import")
    parser.add_argument("--file", metavar="FILE",
                        help="Text file with one PMID, DOI or PubMed/doi.org URL per line")
    parser.add_argument("--biorxiv", nargs="+", metavar="URL_OR_DOI",
                        help="BioRxiv/MedRxiv URLs or DOIs to add as preprints")
    parser.add_argument("--html", metavar="URL",
                        help="Manual one-off: ingest publisher full-text HTML as the "
                             "'publisher-html' tier (upgrades a matching vault stub in "
                             "place, or creates a new entry). OA pages only.")
    parser.add_argument("--doi", metavar="DOI",
                        help="DOI for --html (else auto-detected from the page/URL)")
    parser.add_argument("--selector", metavar="CSS", default=DEFAULT_HTML_SELECTOR,
                        help=f"CSS selector for the --html article body "
                             f"(default {DEFAULT_HTML_SELECTOR!r}, Springer Nature)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview without writing files")
    parser.add_argument("--batch-size", type=int, default=0,
                        help="Stop after N papers added (0=no limit)")
    parser.add_argument("--via", default="manual", metavar="LABEL",
                        help="Provenance recorded in the date-added sidecar "
                             "($NAV_DIR/_added-dates.json): 'manual' (default) or a "
                             "label such as 'digest-save' passed by an importer.")
    args = parser.parse_args()
    global ADDED_VIA
    ADDED_VIA = args.via

    if not args.pmids and not args.ris and not args.file and not args.biorxiv \
            and not args.html:
        parser.print_help()
        sys.exit(1)

    log(f"\n{'='*60}")
    log(f"add-paper.py started {'(DRY RUN)' if args.dry_run else ''}")

    # Load vault index for dedup
    vault_pmids, vault_dois = load_vault_index()
    log(f"Vault index: {len(vault_pmids)} PMIDs, {len(vault_dois)} DOIs")

    # Collect work items: list of (pmid, ris_record_or_None)
    work = []
    not_found = []   # what the user asked for and no PMID was found for

    # RIS file
    if args.ris:
        ris_path = Path(args.ris)
        if not ris_path.exists():
            log(f"RIS file not found: {ris_path}")
            sys.exit(1)
        records = parse_ris(ris_path)
        log(f"Parsed {len(records)} records from {ris_path.name}")
        for rec in records:
            pmid = resolve_ris(rec)
            if pmid:
                work.append((pmid, rec))
            else:
                not_found.append(rec.get("doi") or rec.get("title") or "(RIS record without title)")

    # Identifiers from a file (one per line: PMID, DOI or URL)
    if args.file:
        fpath = Path(args.file)
        if not fpath.exists():
            log(f"PMID file not found: {fpath}")
            sys.exit(1)
        # Allow "12345678  # note" lines. After "# title:" (parse-endnote.py
        # writes these) the title is checked against PubMed's.
        entries = [re.split(r"(?:^|\s)#", line, maxsplit=1) for line in fpath.read_text(encoding="utf-8-sig").splitlines()]
        entries = [(e[0].strip(), e[1].strip() if len(e) > 1 else "") for e in entries if e[0].strip()]
        log(f"Read {len(entries)} identifiers from {fpath.name}")
        for raw, note in entries:
            if raw.isdigit() and note.lower().startswith("title:"):
                pmid = resolve_ris({"pmid": raw, "title": note[6:].strip()})
            else:
                pmid = resolve_to_pmid(raw)
            if pmid:
                work.append((pmid, None))
            else:
                not_found.append(raw)

    # Explicit PMIDs (validate / resolve DOIs to PMIDs first)
    for raw in args.pmids:
        pmid = resolve_to_pmid(raw)
        if pmid:
            work.append((pmid, None))
        else:
            not_found.append(raw)

    # The exit code tells an importer whether everything it asked for is in the
    # vault. "skipped" means already there, which counts as success.
    failed = len(not_found)
    if not_found:
        log(f"NOT ADDED, no PubMed record found for {len(not_found)}: {'; '.join(x[:80] for x in not_found)}")

    # Publisher HTML one-off (manual full-text tier; never automated)
    if args.html:
        log(f"\nIngesting publisher HTML: {args.html}")
        result = add_html_paper(args.html, args.doi, args.selector,
                                vault_pmids, vault_dois, dry_run=args.dry_run)
        log(f"Publisher HTML: {result}")
        failed += result == "failed"

    # BioRxiv/MedRxiv preprints (separate flow; no PMID needed)
    if args.biorxiv:
        log(f"Processing {len(args.biorxiv)} BioRxiv/MedRxiv preprints...")
        biorxiv_counts = {"added": 0, "upgraded": 0, "skipped": 0, "failed": 0}
        for i, raw in enumerate(args.biorxiv):
            log(f"\n-- [{i+1}/{len(args.biorxiv)}] {raw}")
            result = add_biorxiv_paper(raw, vault_pmids, vault_dois,
                                       dry_run=args.dry_run)
            biorxiv_counts[result] += 1
        log(f"\nBioRxiv: Added: {biorxiv_counts['added']} | "
            f"Upgraded: {biorxiv_counts['upgraded']} | "
            f"Skipped: {biorxiv_counts['skipped']} | "
            f"Failed: {biorxiv_counts['failed']}")
        failed += biorxiv_counts["failed"]

    report_left_alone(log)
    if not work:
        if not (args.html or args.biorxiv):
            log("No PMIDs to process.")
        sys.exit(1 if failed else 0)

    log(f"Processing {len(work)} papers...\n")

    counts = {"added": 0, "upgraded": 0, "skipped": 0, "failed": 0}
    for i, (pmid, ris_rec) in enumerate(work):
        log(f"\n-- [{i+1}/{len(work)}] PMID {pmid}")
        try:
            result = add_paper(pmid, vault_pmids, vault_dois,
                               ris_record=ris_rec, dry_run=args.dry_run)
        except Exception as e:   # one paper must never take the batch down
            log(f"  UNEXPECTED ERROR on PMID {pmid}: {type(e).__name__}: {e}; "
                f"counted as failed, continuing")
            result = "failed"
        counts[result] += 1

        # Batch size limit
        if args.batch_size and counts["added"] >= args.batch_size:
            log(f"\nBatch limit reached ({args.batch_size} papers added)")
            remaining = len(work) - i - 1
            if remaining > 0:
                log(f"Remaining: {remaining} papers not processed")
            break

    report_left_alone(log)
    log(f"\n{'='*60}")
    log(f"Added: {counts['added']} | Upgraded: {counts['upgraded']} | Skipped: {counts['skipped']} | "
        f"Failed: {counts['failed']}")
    if LOOKUP_FAILED_PMIDS:
        log(f"Full-text lookup failed (abstract-only for now, nightly stub "
            f"upgrade retries): {' '.join(LOOKUP_FAILED_PMIDS)}")

    if not_found:
        log(f"Not found in PubMed: {len(not_found)} (listed above)")
    sys.exit(1 if failed + counts["failed"] else 0)


if __name__ == "__main__":
    main()
