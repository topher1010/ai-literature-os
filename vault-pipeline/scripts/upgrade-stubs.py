#!/usr/bin/env python3
"""
upgrade-stubs.py — Nightly upgrade of vault papers to best available text.

Automation pulls JATS/XML only (NCBI PMC + Europe PMC); never publisher HTML.
Publisher-HTML ingestion is a manual one-off (add-paper.py --html); this script's
job is to ratchet such papers UP to JATS when it finally appears, and to keep
moving every paper up the full-text ladder (abstract-only < pdf < publisher-html
< JATS); never down (see fulltext_tier.py).

Three phases:
  Phase 1: Abstract-only stubs → JATS full text
    Finds papers with enrichment_status: abstract-only, re-checks NCBI PMC for a
    PMCID, then Europe PMC's fullTextXML (by PMCID), and upgrades with full text
    if available. Sets enrichment_status: pmcid or epmc.

  Phase 2: PDF/Docling text → PMC full text
    Finds papers with enrichment_status: pubmed/llm that have full_text: true
    (from PDF conversion). If PMC has full JATS text that (a) has real body
    sections and (b) is longer than the existing text, replaces with PMC.
    This is safe: truncated or abstract-only PMC responses cannot overwrite
    good Docling text.

  Phase 3: publisher-html → JATS full text (re-entrant)
    Finds papers with enrichment_status: publisher-html and re-checks PMC/EPMC.
    JATS is categorically cleaner than HTML, so it overwrites whenever a real
    body is found (no length test). This is what lets a manually-ingested
    publisher-html paper later become a clean JATS paper.

Run in cron via sync-vault.sh. Processes up to --batch N papers per phase per
run, least recently checked first (check times in $NAV_DIR/_last-checked.json,
see last_checked.py), so every eligible paper is eventually checked.

Network failures (timeouts, dropped connections, 5xx) are logged and the paper
is left as it is. The check is not recorded, so the paper comes first on the
next run. They never abort the batch. If PMC says that it has no full text and
only Europe PMC, the backup, fails, the check counts.

Required env: VAULT_DIR. Optional: LOG_DIR (default ${XDG_STATE_HOME:-~/.local/state}/ai-literature-os/logs).

Usage:
    python upgrade-stubs.py --all           # Check all eligible papers
    python upgrade-stubs.py --batch 5       # Limit to N papers per phase per run
    python upgrade-stubs.py --dry-run --all # Preview without writing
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
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

import last_checked
from fulltext_tier import fulltext_tier
from jats_text import article_root, is_full_text, jats_to_markdown
from pubmed_record import abstract_text
from text_compare import keeps_content, report_left_alone

# ── Configuration ──────────────────────────────────────────────────────────────

VAULT_DIR = Path(os.environ.get("VAULT_DIR") or sys.exit("ERROR: VAULT_DIR not set in environment")).expanduser()
LOG_DIR = Path(os.environ.get("LOG_DIR") or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ai-literature-os/logs").expanduser()
LOG_FILE = LOG_DIR / "upgrade-stubs.log"
NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
EPMC_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"
RATE_LIMIT_DELAY = 0.4
CHECK_SCOPE = "upgrade-stubs"   # key in $NAV_DIR/_last-checked.json

# Set when a request in the current paper's check failed on the network.
_net = {"failed": False}


def _note_net_error(e):
    """404 (no full text there) and 400 (no such ID) are answers. A server that
    is down, busy or blocks us (401, 403, 407, 408, 429) has not answered."""
    if not (isinstance(e, HTTPError) and 400 <= e.code < 500 and e.code not in (401, 403, 407, 408, 429)):
        _net["failed"] = True

FIELD_ORDER = [
    "pmid", "pmcid", "title", "authors", "year", "journal",
    "volume", "issue", "pages", "doi", "type", "publication_types", "retracted",
    "notices", "lab", "full_text",
    "enrichment_status", "subtopics", "key_findings", "related_papers",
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
        pass


# ── Frontmatter parsing (shared with enrich-paper.py) ─────────────────────────

def parse_frontmatter(text):
    match = re.match(r'^---\n(.*?)\n---\n?', text, re.DOTALL)
    if not match:
        return {}, text
    fm_raw = match.group(1)
    body = text[match.end():]
    try:
        import yaml
        fm = yaml.safe_load(fm_raw) or {}
    except ImportError:
        fm = {}
    except Exception:
        fm = {}
    if fm.get("pmid") is not None:
        fm["pmid"] = str(fm["pmid"])
    return fm, body


def write_frontmatter(fm, body):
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
from frontmatter_yaml import append_field as _append_field  # noqa: E402
from safe_write import NoteNotWritten, replace_body as _replace_body, write_text as _write_note  # noqa: E402


# ── NCBI API ───────────────────────────────────────────────────────────────────

def ncbi_get(endpoint, params):
    url = f"{NCBI_BASE}/{endpoint}?{urlencode(params)}"
    time.sleep(RATE_LIMIT_DELAY)
    try:
        with urlopen(url, timeout=30) as r:
            text = r.read().decode("utf-8", errors="replace")
        # An error page, an empty or a cut-off reply is not an answer either.
        if ET.fromstring(text).tag.rsplit("}", 1)[-1] in ("html", "eFetchResult"):
            raise ValueError("an error page instead of an answer")
        return text
    except (OSError, HTTPException, ET.ParseError, ValueError) as e:
        log(f"  Network error: {e}")
        _note_net_error(e)
        return None


def fetch_pmcid_for_pmid(pmid):
    """Check PubMed for a PMCID on a given PMID. Returns PMCID string or None."""
    data = ncbi_get("efetch.fcgi", {"db": "pubmed", "id": pmid, "retmode": "xml"})
    if not data:
        return None
    try:
        root = ET.fromstring(data)
        id_list = root.find(".//PubmedData/ArticleIdList")
        if id_list is None:
            id_list = root.find(".//ArticleIdList")
        if id_list is not None:
            for id_el in id_list.findall("ArticleId"):
                if id_el.get("IdType") == "pmc":
                    return id_el.text
    except ET.ParseError:
        pass
    return None


def fetch_pubmed_abstract(pmid):
    """What an abstract-only note was made from, to see whether it was edited."""
    try:
        article = ET.fromstring(ncbi_get("efetch.fcgi", {"db": "pubmed", "id": pmid, "retmode": "xml"}) or "").find(".//PubmedArticle")
    except ET.ParseError:
        article = None
    return abstract_text(article) if article is not None else None


def esearch_doi_to_pmid(doi):
    """Resolve a DOI to a PMID via NCBI esearch. Returns PMID string or None.

    Used for publisher-html papers that were added by DOI and have no PMID, so
    the PMC/EPMC JATS lookups have a key to search on.
    """
    data = ncbi_get("esearch.fcgi", {"db": "pubmed", "term": f"{doi}[doi]"})
    if not data:
        return None
    try:
        root = ET.fromstring(data)
        ids = [el.text for el in root.findall(".//IdList/Id") if el.text]
        return ids[0] if ids else None
    except ET.ParseError:
        return None


def fetch_pmc_text(pmcid):
    """Fetch PMC full text as markdown. Returns string or None."""
    pmcid_num = re.sub(r'^PMC', '', str(pmcid))
    data = ncbi_get("efetch.fcgi", {
        "db": "pmc", "id": pmcid_num, "retmode": "xml",
    })
    return _article(data, "PMC")


def _article(data, server):
    """An answer as Markdown, or None. Anything that is not an article (an error
    page, an empty reply) is a failed lookup, not "there is no full text"."""
    if data is None:
        return None
    try:
        return jats_to_markdown(article_root(data))
    except ValueError as e:
        log(f"  {server}: {e}")
        _net["failed"] = True
        return None


# ── Europe PMC full text ─────────────────────────────────────────────────────

def _http_get(url, timeout=30):
    """Plain GET via urllib. Returns decoded text or None. (Europe PMC is not
    behind the Cloudflare TLS-fingerprint block that forces curl on BioRxiv.)"""
    time.sleep(RATE_LIMIT_DELAY)
    try:
        with urlopen(url, timeout=timeout) as r:
            return r.read().decode("utf-8", errors="replace")
    except (OSError, HTTPException) as e:
        # 404 (no full text in EPMC) arrives here as an HTTPError; expected miss.
        # OSError, not URLError: a read timeout raises a bare TimeoutError, which
        # used to escape and kill the run. The stub stays
        # abstract-only and is re-checked on the next nightly run.
        log(f"  EPMC: {type(e).__name__}: {e}")
        _note_net_error(e)
        return None


def fetch_epmc_pmcid(pmid):
    """Query Europe PMC for a PMCID linked to a PMID. Returns 'PMC…' or None.

    EPMC's link table sometimes surfaces a PMCID that PubMed's own ArticleIdList
    (used by fetch_pmcid_for_pmid) hasn't linked yet; that gap is EPMC's real
    value. We then fetch the text via NCBI efetch db=pmc, which is more capable
    than EPMC's own fullTextXML (verified: papers 404 on EPMC fullTextXML but
    return full JATS from NCBI).
    """
    url = f"{EPMC_BASE}/search?query=ext_id:{pmid}+src:med&resultType=core&format=json"
    time.sleep(RATE_LIMIT_DELAY)
    try:
        with urlopen(url, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
    except (OSError, HTTPException, json.JSONDecodeError) as e:
        log(f"  EPMC search: {e}")
        _note_net_error(e)
        return None
    results = (data.get("resultList") or {}).get("result") or []
    if not results:
        return None
    rec = results[0]
    if rec.get("inEPMC") == "Y" or rec.get("pmcid"):
        return rec.get("pmcid")
    return None


def fetch_epmc_fulltext(pmcid):
    """Backup: fetch Europe PMC's own OA fullTextXML by PMCID (for the rare case
    NCBI efetch db=pmc can't render a body). Returns markdown or None."""
    pmcid_norm = pmcid if str(pmcid).startswith("PMC") else f"PMC{pmcid}"
    data = _http_get(f"{EPMC_BASE}/{pmcid_norm}/fullTextXML", timeout=60)
    return _article(data, "Europe PMC")


def fetch_best_jats(pmid, known_pmcid=None):
    """Resolve the best JATS full text for a PMID.

    PMCID discovery: NCBI pubmed ArticleIdList, then Europe PMC's link table.
    Text fetch: NCBI efetch db=pmc (most capable), with EPMC fullTextXML as a
    backup. Returns (markdown, source, pmcid) with source 'pmcid' (standard
    NCBI discovery) or 'epmc' (EPMC discovered the PMCID or supplied the body),
    or (None, None, pmcid) if no real body is available anywhere.
    """
    pmcid = known_pmcid or fetch_pmcid_for_pmid(pmid)
    src = "pmcid"
    if not pmcid:
        epmc_pmcid = fetch_epmc_pmcid(pmid)
        if epmc_pmcid:
            pmcid, src = epmc_pmcid, "epmc"   # EPMC earned the discovery
    if not pmcid:
        return None, None, None
    failed_before, _net["failed"] = _net["failed"], False
    pmc_text = fetch_pmc_text(pmcid)
    pmc_answered = not _net["failed"]
    _net["failed"] |= failed_before
    if is_full_text(pmc_text):
        return pmc_text, src, pmcid
    # NCBI couldn't render a full body; last-ditch EPMC OA XML.
    epmc_text = fetch_epmc_fulltext(pmcid)
    if is_full_text(epmc_text):
        return epmc_text, "epmc", pmcid
    if pmc_answered:
        # PMC itself said that it has no full text, so the paper was checked. If a
        # backup that is down counted as a failed check, papers whose publisher
        # releases no text would come first every night and take every slot.
        _net["failed"] = failed_before
    return None, None, pmcid


# ── Per-file driver ────────────────────────────────────────────────────────────

def upgrade_file(filepath, dry_run=False):
    """Returns 'upgraded', 'skipped', or 'failed'."""
    filepath = Path(filepath)
    log(f"\n-- {filepath.name}")

    text = filepath.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(text)

    if not fm:
        log("  No frontmatter — skipping")
        return "skipped"

    pmid = fm.get("pmid")
    if not pmid:
        log("  No PMID — skipping")
        return "skipped"

    if fm.get("enrichment_status") != "abstract-only":
        log(f"  Status is {fm.get('enrichment_status')!r} — skipping")
        return "skipped"

    # Look for full JATS text: NCBI PMC (re-check for a new PMCID), then Europe PMC.
    # A known PMCID is no reason to skip: the paper is abstract-only because an
    # earlier fetch failed, or because PMC had only the abstract at the time.
    log(f"  Checking PMC / Europe PMC for full text (PMID {pmid}, {fm.get('pmcid') or 'no PMCID yet'})...")
    md, src, pmcid = fetch_best_jats(pmid, known_pmcid=fm.get("pmcid"))
    if not md:
        # No body anywhere yet. If NCBI surfaced a PMCID (abstract-only in PMC),
        # save it for reference but keep status abstract-only.
        if pmcid and not fm.get("pmcid"):
            if dry_run:
                log(f"  [DRY RUN] Would save PMCID {pmcid}; no full body yet")
                return "skipped"
            fm["pmcid"] = pmcid
            _write_note(filepath, write_frontmatter(fm, body))
            log(f"  Saved PMCID {pmcid} but no full body yet; staying abstract-only")
            return "skipped"
        log("  No full text found yet (PMC/EPMC)")
        return "skipped"

    log(f"  {src.upper()} full text: {len(md)} chars")
    if not keeps_content(body, md, filepath.name, log, more=lambda: fetch_pubmed_abstract(pmid)):
        return "skipped"

    if dry_run:
        log(f"  [DRY RUN] Would upgrade to {src} status")
        return "upgraded"

    # Update frontmatter and replace body with the JATS full text
    if pmcid:
        fm["pmcid"] = pmcid
    fm["full_text"] = True
    fm["enrichment_status"] = src
    new_body = "\n" + md + "\n"
    _replace_body(filepath, write_frontmatter(fm, new_body), log)
    log(f"  Upgraded to {src} status")
    return "upgraded"


def upgrade_to_pmc(filepath, dry_run=False):
    """Upgrade a PDF-converted or pubmed-enriched paper to PMC full text.
    Only replaces if PMC text has body sections AND is longer than existing text.
    Returns 'upgraded', 'skipped', or 'failed'."""
    filepath = Path(filepath)
    log(f"\n-- {filepath.name} [PMC upgrade check]")

    text = filepath.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(text)

    if not fm:
        log("  No frontmatter — skipping")
        return "skipped"

    pmid = fm.get("pmid")
    if not pmid:
        log("  No PMID — skipping")
        return "skipped"

    # Find or fetch PMCID
    pmcid = fm.get("pmcid")
    if not pmcid:
        log(f"  Checking PubMed for PMCID (PMID {pmid})...")
        pmcid = fetch_pmcid_for_pmid(pmid)
        if not pmcid:
            log("  No PMCID found — skipping")
            return "skipped"
        log(f"  Found PMCID: {pmcid}")

    # Fetch PMC text
    pmc_text = fetch_pmc_text(pmcid)
    if not pmc_text:
        log(f"  PMC fetch failed for {pmcid}")
        return "failed"

    # Belt: must have real body sections (not just abstract)
    if not is_full_text(pmc_text):
        log(f"  PMC returned abstract-only (no body sections) — keeping existing text")
        # Save PMCID for reference if we didn't have it
        if not fm.get("pmcid"):
            if dry_run:
                log(f"  [DRY RUN] Would save PMCID {pmcid}; existing body kept")
                return "skipped"
            fm["pmcid"] = pmcid
            _write_note(filepath, write_frontmatter(fm, body))
            log(f"  Saved PMCID but kept existing body")
        return "skipped"

    # Suspenders: PMC text must be longer than existing body
    existing_len = len(body.strip())
    pmc_len = len(pmc_text.strip())
    if pmc_len <= existing_len:
        log(f"  PMC text ({pmc_len} chars) is not longer than existing ({existing_len} chars) — keeping existing")
        if not fm.get("pmcid"):
            fm["pmcid"] = pmcid
            _write_note(filepath, write_frontmatter(fm, body))
        return "skipped"

    if not keeps_content(body, pmc_text, filepath.name, log):
        return "skipped"

    log(f"  PMC full text: {pmc_len} chars (existing: {existing_len} chars) — upgrading")

    if dry_run:
        log(f"  [DRY RUN] Would upgrade to pmcid status")
        return "upgraded"

    # Replace body with PMC text
    fm["pmcid"] = pmcid
    fm["full_text"] = True
    fm["enrichment_status"] = "pmcid"
    new_body = "\n" + pmc_text + "\n"
    _replace_body(filepath, write_frontmatter(fm, new_body), log)
    log(f"  Upgraded PDF/pubmed text to PMC full text")
    return "upgraded"


def upgrade_html_to_jats(filepath, dry_run=False):
    """Re-check a publisher-html paper for JATS/XML (PMC, then Europe PMC).

    JATS is categorically cleaner than publisher HTML, so upgrade whenever a real
    body is found; regardless of length (clean JATS may be shorter than verbose
    HTML, so the length test in upgrade_to_pmc() would wrongly block it). This is
    the re-entrant rung that lets a manually-ingested publisher-html paper ratchet
    up to JATS once PMC/EPMC finally index it. Returns 'upgraded'/'skipped'/'failed'.
    """
    filepath = Path(filepath)
    log(f"\n-- {filepath.name} [publisher-html -> JATS check]")

    text = filepath.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(text)

    if not fm:
        log("  No frontmatter; skipping")
        return "skipped"

    if fm.get("enrichment_status") != "publisher-html":
        log(f"  Status is {fm.get('enrichment_status')!r}; skipping")
        return "skipped"

    pmid = fm.get("pmid")
    if not pmid:
        # publisher-html papers may have been added by DOI only; resolve a PMID
        # so PMC/EPMC have a search key.
        doi = fm.get("doi")
        if doi:
            log(f"  No PMID; resolving DOI {doi} via esearch...")
            pmid = esearch_doi_to_pmid(doi)
            if pmid:
                fm["pmid"] = pmid
                log(f"    -> PMID {pmid}")
        if not pmid:
            log("  No PMID/DOI route to PMC/EPMC; keeping publisher-html")
            return "skipped"

    md, src, pmcid = fetch_best_jats(pmid, known_pmcid=fm.get("pmcid"))
    if not md:
        log("  No JATS full text yet (PMC/EPMC); keeping publisher-html")
        return "skipped"

    # Monotonicity guard: only ever move *up* the ladder.
    new_tier = fulltext_tier({"enrichment_status": src, "full_text": True})
    old_tier = fulltext_tier(fm)
    if new_tier <= old_tier:
        log(f"  {src} (tier {new_tier}) not better than current (tier {old_tier}); keeping")
        return "skipped"

    if not keeps_content(body, md, filepath.name, log):
        return "skipped"

    log(f"  {src.upper()} full text: {len(md)} chars; upgrading from publisher-html")

    if dry_run:
        log(f"  [DRY RUN] Would upgrade publisher-html -> {src}")
        return "upgraded"

    if pmcid:
        fm["pmcid"] = pmcid
    fm["full_text"] = True
    fm["enrichment_status"] = src
    new_body = "\n" + md + "\n"
    _replace_body(filepath, write_frontmatter(fm, new_body), log)
    log(f"  Upgraded publisher-html -> {src}")
    return "upgraded"


# ── CLI ────────────────────────────────────────────────────────────────────────

def _check(f, phase_fn, dry_run):
    """Run one phase's check on one paper and record the check time, unless
    this is a dry run or a request failed on the network."""
    _net["failed"] = False
    try:
        result = phase_fn(f, dry_run=dry_run)
    except NoteNotWritten as e:
        log(f"  ERROR: {e}")
        result = "failed"
    if not dry_run and not _net["failed"]:
        last_checked.record_checked(CHECK_SCOPE, f.name, log=log)
    return result


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", help=".md files to check")
    parser.add_argument("--all", action="store_true",
                        help="All abstract-only stubs")
    parser.add_argument("--batch", type=int, default=0,
                        help="Limit to N papers per run (0 = unlimited)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview without writing")
    args = parser.parse_args()

    if not args.all and not args.files:
        parser.print_help()
        sys.exit(1)

    # Phase 1: abstract-only stubs → PMC/EPMC JATS
    abstract_targets = []
    # Phase 2: PDF/pubmed papers that might benefit from cleaner PMC JATS
    pmc_upgrade_targets = []
    # Phase 3: publisher-html papers → PMC/EPMC JATS once it appears (re-entrant)
    html_recheck_targets = []

    def _classify(fm, f):
        status = fm.get("enrichment_status", "")
        if status == "abstract-only" and fm.get("pmid"):
            abstract_targets.append(f)
        elif status == "publisher-html":
            html_recheck_targets.append(f)
        elif status in ("pubmed", "llm") and fm.get("pmid") and fm.get("full_text"):
            # Has full text (from PDF/Docling) but might upgrade to cleaner PMC
            pmc_upgrade_targets.append(f)
        else:
            return False
        return True

    if args.all:
        for f in sorted(VAULT_DIR.glob("*.md")):
            if f.name.startswith("_"):
                continue
            fm, _ = parse_frontmatter(f.read_text(encoding="utf-8"))
            _classify(fm, f)

        times = last_checked.load_times(CHECK_SCOPE, log=log)
        abstract_targets = last_checked.order_least_recent(abstract_targets, times)
        pmc_upgrade_targets = last_checked.order_least_recent(pmc_upgrade_targets, times)
        html_recheck_targets = last_checked.order_least_recent(html_recheck_targets, times)
        if args.batch > 0:
            abstract_targets = abstract_targets[:args.batch]
            pmc_upgrade_targets = pmc_upgrade_targets[:args.batch]
            html_recheck_targets = html_recheck_targets[:args.batch]
        log(f"Found {len(abstract_targets)} abstract-only stubs + "
            f"{len(pmc_upgrade_targets)} PDF/pubmed candidates + "
            f"{len(html_recheck_targets)} publisher-html papers "
            f"(batch={args.batch or 'all'})")
    else:
        # Explicit files: route each by its own enrichment_status. Unmatched
        # files fall to the abstract-only path, which logs why it skips them.
        for fp in args.files:
            f = Path(fp)
            if not f.exists():
                abstract_targets.append(f)  # surfaces a "Not found" below
                continue
            fm, _ = parse_frontmatter(f.read_text(encoding="utf-8"))
            if not _classify(fm, f):
                abstract_targets.append(f)

    counts = {"upgraded": 0, "skipped": 0, "failed": 0}

    # Phase 1: upgrade abstract-only stubs
    for f in abstract_targets:
        if not f.exists():
            log(f"Not found: {f}")
            counts["failed"] += 1
            continue
        result = _check(f, upgrade_file, args.dry_run)
        counts[result] += 1

    # Phase 2: upgrade PDF/pubmed papers to PMC where available and better
    for f in pmc_upgrade_targets:
        if not f.exists():
            log(f"Not found: {f}")
            counts["failed"] += 1
            continue
        result = _check(f, upgrade_to_pmc, args.dry_run)
        counts[result] += 1

    # Phase 3: re-check publisher-html papers for JATS (PMC/EPMC)
    for f in html_recheck_targets:
        if not f.exists():
            log(f"Not found: {f}")
            counts["failed"] += 1
            continue
        result = _check(f, upgrade_html_to_jats, args.dry_run)
        counts[result] += 1

    log(f"\n{'='*60}")
    log(f"Upgraded: {counts['upgraded']} | Skipped: {counts['skipped']} | "
        f"Failed: {counts['failed']}")
    report_left_alone(log)


if __name__ == "__main__":
    main()
