#!/usr/bin/env python3
"""
enrich-paper.py — Tier 2: enrich vault YAML frontmatter using PubMed metadata.

Searches PubMed for each vault file, fetches canonical metadata (title, authors,
journal, DOI, MeSH terms, abstract), and updates frontmatter. Preserves all
manually-curated fields: key_findings (unless empty), lab, type, related_papers.

PubMed search strategy (in order of reliability):
    1. Existing PMID in frontmatter -> fetch directly
    2. DOI in frontmatter -> DOI field lookup
    3. First author + first page number  (most reliable text search)
    4. First author + year + title keywords (fallback)

Every match is verified: the record's abstract must be in the text. A title is
not enough, because a correction or a comment prints the title of the paper it
is about. Without an abstract in the record, the title must be at the start of
the text, and text and record must agree on whether this is a correction, a
comment or the like. A DOI that turns out to belong to another paper is removed
from a converted note. Uncertain matches are rejected: false negatives are always
preferable to false positives in this enrichment step.

Usage:
    python enrich-paper.py FILE [FILE ...]   # Enrich specific files
    python enrich-paper.py --all             # All files missing PMID
    python enrich-paper.py --dry-run FILE    # Preview changes without writing
    python enrich-paper.py --force FILE      # Re-fetch even if PMID present

Required env: VAULT_DIR. Optional: LOG_DIR (default ${XDG_STATE_HOME:-~/.local/state}/ai-literature-os/logs).
"""

import argparse
import json
import os
import re
import sys
import time
import datetime
from pathlib import Path
from urllib.request import urlopen
from urllib.parse import urlencode
from http.client import HTTPException
from urllib.error import HTTPError
import xml.etree.ElementTree as ET

from note_fields import NOTICE_TYPES, notice_kind
from pubmed_record import parse_article, status_fields, without_labels
from text_compare import share_found, text_runs

# ── Configuration ──────────────────────────────────────────────────────────────

VAULT_DIR = Path(os.environ.get("VAULT_DIR") or sys.exit("ERROR: VAULT_DIR not set in environment")).expanduser()
LOG_DIR = Path(os.environ.get("LOG_DIR") or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ai-literature-os/logs").expanduser()
LOG_FILE = LOG_DIR / "enrich-paper.log"
NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
RATE_LIMIT_DELAY = 0.4   # stay under 3 req/sec (NCBI limit without API key)
SIMILARITY_THRESHOLD = 0.60

PRESERVE_IF_NONEMPTY = {"key_findings", "related_papers", "lab", "type", "full_text",
                        "tags", "integrated"}

FIELD_ORDER = [
    "pmid", "pmcid", "title", "authors", "year", "journal",
    "volume", "issue", "pages", "doi", "type", "publication_types", "retracted",
    "notices", "lab", "full_text",
    "enrichment_status", "subtopics", "key_findings", "related_papers",
]

JUNK_TITLE_PATTERNS = [
    r'^research\s+article',
    r'^original\s+article',
    r'^review\s+article',
    r'^techniques\s+and\s+resources',
    r'^basic\s+science',
    r'^brief\s+communication',
    r'^short\s+communication',
    r'^letter\s+to\s+the\s+editor',
    r'^editorial',
    r'^commentary',
    r'^perspective',
    r'^open\s+access',
    r'^clinical\s*[-–]\s*',
    r'^glyph',
    r'^\*?for\s+correspondence',
    r'^https?://',
    r'^doi:',
]

KNOWN_JOURNALS = {
    "gastroenterology", "hepatology", "diabetes", "obesity", "nature",
    "science", "cell", "lancet", "nejm", "pnas", "plos", "bmc",
    "metabolism", "endocrinology", "neuroscience", "appetite", "nutrients",
    "aging", "geroscience", "biorxiv", "medrxiv", "jci", "gut",
    "cellmetabolism", "cellreports", "naturemetabolism", "natureaging",
    "naturecommunications", "natureneuroscience", "molecularmetabolism",
    "agingcell",
}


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


# ── Frontmatter parsing ────────────────────────────────────────────────────────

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
        fm = _parse_fm_minimal(fm_raw)
    except Exception as e:
        log(f"  YAML parse error: {e}")
        fm = {}
    if fm.get("year") is not None:
        try:
            fm["year"] = int(str(fm["year"])[:4])
        except (ValueError, TypeError):
            pass
    if fm.get("pmid") is not None:
        fm["pmid"] = str(fm["pmid"])
    return fm, body


def _parse_fm_minimal(text):
    result = {}
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r'^(\w+):\s*$', line)
        if m:
            key = m.group(1)
            items = []
            i += 1
            while i < len(lines) and lines[i].startswith("  - "):
                items.append(lines[i][4:].strip().strip('"'))
                i += 1
            result[key] = items
            continue
        m = re.match(r'^(\w+):\s*\[(.*)\]\s*$', line)
        if m:
            key, raw = m.group(1), m.group(2)
            result[key] = [x.strip().strip('"') for x in raw.split(",") if x.strip()]
            i += 1
            continue
        m = re.match(r'^(\w+):\s*(.*)', line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val.startswith('"') and val.endswith('"'):
                val = val[1:-1]
            elif val.lower() == "true":
                val = True
            elif val.lower() == "false":
                val = False
            elif re.match(r'^\d{4}$', val):
                val = int(val)
            result[key] = val
        i += 1
    return result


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
from safe_write import NoteNotWritten, write_text as _write_note  # noqa: E402


# ── NCBI API ───────────────────────────────────────────────────────────────────

# Set when a request in the current paper's lookup got no usable answer. A
# lookup that failed is not a paper PubMed does not have, so enrich_file()
# writes nothing for it (same flag as upgrade-stubs.py / upgrade-preprints.py).
_net = {"failed": False}


def ncbi_get(endpoint, params):
    url = f"{NCBI_BASE}/{endpoint}?{urlencode(params)}"
    time.sleep(RATE_LIMIT_DELAY)
    try:
        with urlopen(url, timeout=20) as r:
            text = r.read().decode("utf-8", errors="replace")
        if not text.strip():
            log("  Empty reply from PubMed")
            _net["failed"] = True
            return None
        return text
    except (OSError, HTTPException) as e:
        # OSError, not URLError: a read timeout raises a bare TimeoutError.
        log(f"  Network error: {e}")
        # Only a 404 is an answer. A 403 is a block or a filtering proxy, and
        # a 400 or 408 says nothing about the paper.
        if not (isinstance(e, HTTPError) and e.code == 404):
            _net["failed"] = True
        return None


def search_pmids(query):
    data = ncbi_get("esearch.fcgi", {
        "db": "pubmed", "term": query, "retmode": "json", "retmax": 5,
    })
    if not data:
        return []
    try:
        return json.loads(data)["esearchresult"]["idlist"]
    except Exception as e:
        log(f"  Unusable PubMed search reply: {type(e).__name__}: {e}")
        _net["failed"] = True
        return []


def fetch_article(pmid):
    data = ncbi_get("efetch.fcgi", {"db": "pubmed", "id": pmid, "retmode": "xml"})
    if not data:
        return None
    try:
        root = ET.fromstring(data)
        article = root.find(".//PubmedArticle")
        return parse_article(article) if article is not None else None
    except ET.ParseError as e:
        log(f"  XML parse error: {e}")
        _net["failed"] = True
        return None


# ── Title matching ─────────────────────────────────────────────────────────────

def title_similarity(t1, t2):
    stop = {"a", "an", "the", "of", "in", "for", "and", "or", "is", "to",
            "by", "on", "at", "its", "with", "from", "that", "this", "not",
            "are", "was", "as", "it", "be", "into", "via", "but"}
    w1 = {w for w in re.findall(r'\b[a-z]{2,}\b', t1.lower()) if w not in stop}
    w2 = {w for w in re.findall(r'\b[a-z]{2,}\b', t2.lower()) if w not in stop}
    if not w1 or not w2:
        return 0.0
    return len(w1 & w2) / max(len(w1), len(w2))


def title_in_body(pubmed_title, body):
    """Check if the PubMed title appears in the markdown body text."""
    if not pubmed_title or not body:
        return False
    body_norm = re.sub(r'\s+', ' ', body.lower())
    title_norm = re.sub(r'\s+', ' ', pubmed_title.lower()).strip().rstrip(".")
    if title_norm in body_norm:
        return True
    words = [w for w in re.findall(r'[a-z]{3,}', title_norm)]
    if len(words) < 3:
        return False
    threshold = int(len(words) * 0.8)
    window_size = max(len(title_norm) * 3, 300)
    for i in range(0, len(body_norm) - 50, 50):
        chunk = body_norm[i:i + window_size]
        hits = sum(1 for w in words if w in chunk)
        if hits >= threshold:
            return True
    return False


def _author_surnames(names):
    """Lowercased, accent-stripped surnames from a list of author-name strings.

    Handles 'First M. Last' and 'Last, First' formats. Used to cross-check a
    PubMed candidate's authors against the vault file's existing authors, so a
    vocabulary-only title/body match can't bind a paper to an unrelated record
    that merely shares generic title words (policy and guideline papers are
    the usual victims).
    """
    import unicodedata
    out = set()
    for a in names or []:
        a = str(a).strip()
        if not a:
            continue
        head = a.split(",")[0].strip() if "," in a else a
        if not head:
            continue
        last = head.split()[-1]
        last = unicodedata.normalize("NFKD", last.lower())
        last = "".join(c for c in last if not unicodedata.combining(c))
        last = re.sub(r"[^a-z]", "", last)
        if len(last) >= 3:
            out.add(last)
    return out


MIN_ABSTRACT_WORDS = 40   # a shorter one proves nothing


def title_and_kind(title):
    """A title for title_similarity(), in which "Correction: X" is not like "X"."""
    return "" if notice_kind(str(title or "")) else str(title or "")


def another_paper(fm, art, body):
    """Why a note is about, or merely mentions, the paper of a PubMed record
    rather than being it. None if nothing says so."""
    about = notice_kind(body) or notice_kind(str(fm.get("title") or ""))
    record_about = art.get("type") in NOTICE_TYPES or notice_kind(art.get("title"))
    if about and not record_about:
        return f"the text says it is a {about}"
    abstract = art.get("abstract") or ""
    if len(abstract.split()) >= MIN_ABSTRACT_WORDS and len(body.split()) >= 200:
        share = share_found(without_labels(abstract), text_runs(body))
        if share < 0.4:
            return f"only {share:.0%} of that paper's abstract is in the text"
    elif art.get("title") and len(body.split()) >= 200:
        if share_found(art["title"], text_runs(" ".join(body.split()[:200]))) < 0.8:
            return "that paper has no abstract to compare, and its title is not at the start of the text"
        if record_about and not about and art.get("type") in ("correction notice", "retraction notice"):
            return f"it is a {art['type']}, and the text does not say so"
    return None


def confirm_match(fm, art, strategy, body=""):
    """Verify a PubMed candidate is the correct paper.

    Policy: reject if there is any doubt. Unenriched is always preferable to
    a false positive that leads to wrong citations.
    """
    pubmed_title = art.get("title", "")
    if not pubmed_title:
        return False
    why_not = another_paper(fm, art, body or "")
    if why_not:
        log(f"  REJECTED [{strategy}] PMID {art.get('pmid')}: {why_not}")
        return False

    # Author cross-check (non-DOI strategies only; a DOI is a unique identifier
    # and is exempt): if the vault file already lists authors, require at least
    # one candidate surname to overlap. This blocks a vocabulary-only body match
    # from binding an unrelated PubMed record that shares generic title words.
    if strategy != "doi":
        vault_surnames = _author_surnames(fm.get("authors") or [])
        cand_surnames = _author_surnames(art.get("authors") or [])
        if vault_surnames and cand_surnames and not (vault_surnames & cand_surnames):
            log(f"  REJECTED [{strategy}]: no author overlap with vault frontmatter")
            log(f"    vault authors:  {sorted(vault_surnames)[:4]}")
            log(f"    pubmed authors: {sorted(cand_surnames)[:4]}")
            return False

    body_hit = body and title_in_body(pubmed_title, body)
    vault_title = str(fm.get("title", ""))
    fm_sim = title_similarity(vault_title, pubmed_title) if vault_title else 0.0

    MIN_TITLE_WORDS = 6
    if body_hit:
        stop = {"a", "an", "the", "of", "in", "for", "and", "or", "is", "to",
                "by", "on", "at", "its", "with", "from", "that", "this", "not"}
        content_words = [w for w in re.findall(r'\b[a-z]{2,}\b', pubmed_title.lower())
                         if w not in stop]
        if len(content_words) >= MIN_TITLE_WORDS:
            return True
        pubmed_authors = art.get("authors", [])
        body_lower = body.lower() if body else ""
        for author in pubmed_authors[:5]:
            last = author.split()[-1].lower().rstrip(".")
            if len(last) >= 3 and last in body_lower:
                return True
        log(f"  Short title ({len(content_words)} content words) — no author confirmed in body")
        log(f"    pubmed: {pubmed_title[:70]}")
        return False

    if strategy == "doi" and fm_sim >= SIMILARITY_THRESHOLD:
        log(f"  Body text miss but DOI + title similarity OK (sim={fm_sim:.2f})")
        return True

    if vault_title:
        log(f"  REJECTED (sim={fm_sim:.2f}) [{strategy}] — title not confirmed in body text")
        log(f"    vault:  {vault_title[:70]}")
        log(f"    pubmed: {pubmed_title[:70]}")
    else:
        log(f"  REJECTED [{strategy}] — title not found in body text, no frontmatter title")
        log(f"    pubmed: {pubmed_title[:70]}")
    return False


# ── Search strategy ────────────────────────────────────────────────────────────

def is_suspicious_title(title):
    if not title or not title.strip():
        return True
    t = title.strip()
    if len(t) < 15:
        return True
    for pat in JUNK_TITLE_PATTERNS:
        if re.match(pat, t, re.IGNORECASE):
            return True
    if "GLYPH" in t or "͸" in t or "͵" in t:
        return True
    return False


def year_from_filename(filepath):
    stem = Path(filepath).stem
    m = re.search(r'((?:19|20)\d{2})', stem)
    return int(m.group(1)) if m else None


def best_year(fm, filepath):
    """Return the most trustworthy year: filename > frontmatter."""
    fn_year = year_from_filename(filepath)
    fm_year = fm.get("year")
    if fn_year:
        return fn_year
    if fm_year and isinstance(fm_year, int) and 1950 <= fm_year <= 2030:
        return fm_year
    return None


def first_page(pages_str):
    m = re.match(r'(\d+)', str(pages_str or ""))
    return m.group(1) if m else ""


def first_author_last(fm, filepath):
    authors = fm.get("authors", [])
    if authors:
        return str(authors[0]).split()[-1].rstrip(".")
    stem = Path(filepath).stem
    parts = stem.split("_")
    name_parts = []
    for p in parts:
        if re.match(r'^(19|20)\d{2}$', p):
            break
        if re.match(r'^[A-Z]{2,}$', p) or re.search(r'\d', p):
            break
        name_parts.append(p)
        if len(name_parts) > 1 and p[0].isupper():
            break
    candidate = " ".join(name_parts) if name_parts else ""
    if candidate.lower().replace("-", "").replace(" ", "") in KNOWN_JOURNALS:
        log(f"  Filename starts with journal name '{candidate}', not author")
        return ""
    return candidate


def find_pubmed_record(fm, filepath, body="", force=False):
    """Locate PubMed record. Returns (article_dict, strategy) or (None, reason)."""
    if fm.get("pmid") and not force:
        log(f"  Already has PMID {fm['pmid']} — skipping (use --force to refresh)")
        return None, "already_enriched"

    if fm.get("pmid") and force:
        log(f"  Force-fetching PMID {fm['pmid']}")
        art = fetch_article(str(fm["pmid"]))
        if art:
            return art, "pmid"

    if fm.get("doi"):
        doi = str(fm["doi"]).strip()
        log(f"  Trying DOI: {doi}")
        pmids = search_pmids(f"{doi}[aid]")
        if pmids:
            art = fetch_article(pmids[0])
            if art and confirm_match(fm, art, "doi", body):
                return art, "doi"
            if art and not fm.get("pmid") and another_paper(fm, art, body) \
                    and not title_similarity(title_and_kind(fm.get("title")), title_and_kind(art.get("title"))) >= SIMILARITY_THRESHOLD:
                # Taken from the converted text. Left in the note it would make
                # the paper it belongs to look as if it were in the vault.
                log(f"  WARNING: DOI {doi} belongs to another paper (PMID {art.get('pmid')}); removed from this note")
                fm["doi"] = ""

    author = first_author_last(fm, filepath)
    year = best_year(fm, filepath)
    pages = first_page(fm.get("pages", ""))
    title = str(fm.get("title", ""))

    title_usable = not is_suspicious_title(title)
    if not title_usable:
        if title:
            log(f"  Suspicious title ignored: {title[:60]}")
        title = ""

    if not title and body:
        for line in body.strip().split("\n")[:30]:
            stripped = line.strip().lstrip("#").strip()
            if stripped and len(stripped) > 15 and not stripped.startswith("<!--"):
                if not is_suspicious_title(stripped):
                    title = stripped
                    log(f"  Using title from body: {title[:70]}")
                    break

    if author and pages:
        query = f"{author}[auth] {pages}[pg]"
        log(f"  Trying author+page: {query}")
        pmids = search_pmids(query)
        for pmid in pmids[:3]:
            art = fetch_article(pmid)
            if art and confirm_match(fm, art, "author+page", body):
                return art, "author+page"

    stop = {"a", "an", "the", "of", "in", "for", "and", "or", "is", "to",
            "by", "on", "at", "with", "from"}
    keywords = [w for w in re.findall(r'\b[a-zA-Z]{4,}\b', title)
                if w.lower() not in stop][:4]
    if author and keywords:
        query = f"{author}[auth] {' '.join(keywords)}"
        if year:
            query += f" {year}[pdat]"
        log(f"  Trying author+keywords: {query}")
        pmids = search_pmids(query)
        for pmid in pmids[:3]:
            art = fetch_article(pmid)
            if art and confirm_match(fm, art, "author+keywords", body):
                return art, "author+keywords"

    if len(keywords) >= 3:
        query = " ".join(keywords)
        if year:
            query += f" {year}[pdat]"
        log(f"  Trying title keywords: {query}")
        pmids = search_pmids(query)
        for pmid in pmids[:3]:
            art = fetch_article(pmid)
            if art and confirm_match(fm, art, "title", body):
                return art, "title"

    if author and year:
        query = f"{author}[auth] {year}[pdat]"
        log(f"  Trying filename-only: {query}")
        pmids = search_pmids(query)
        for pmid in pmids[:5]:
            art = fetch_article(pmid)
            if art and confirm_match(fm, art, "filename", body):
                return art, "filename"

    if author and not year:
        query = f"{author}[auth]"
        log(f"  Trying author-only: {query}")
        pmids = search_pmids(query)
        for pmid in pmids[:5]:
            art = fetch_article(pmid)
            if art and confirm_match(fm, art, "author-only", body):
                return art, "author-only"

    return None, "not_found"


def findings_from_abstract(abstract, n=4):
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


def merge_pubmed(fm, art):
    fm = dict(fm)
    changes = []

    def update(key, new_val, note=None):
        if new_val is None or new_val == "":
            return
        old = fm.get(key)
        if key in PRESERVE_IF_NONEMPTY and old:
            return
        if new_val != old:
            fm[key] = new_val
            label = note or key
            changes.append(f"{label}: {str(old)[:35]!r} -> {str(new_val)[:35]!r}")

    update("pmid",    art.get("pmid"))
    update("pmcid",   art.get("pmcid"))
    update("title",   art.get("title"))
    update("authors", art.get("authors"))
    update("doi",     art.get("doi"))
    update("year",    art.get("year"))
    update("journal", art.get("journal"))
    update("volume",  art.get("volume") or None)
    update("issue",   art.get("issue") or None)
    update("pages",   art.get("pages") or None)

    # "primary" is what a converted PDF starts with; any other type is the user's.
    status = status_fields(art)
    if (fm.get("type") or "primary") == "primary" != status["type"]:
        changes.append(f"type: {fm.get('type')!r} -> {status['type']!r}")
        fm["type"] = status["type"]
    for key in ("publication_types", "retracted", "notices"):
        update(key, status[key])

    mesh = art.get("mesh_terms", [])
    existing = fm.get("subtopics", [])
    if isinstance(existing, str):
        existing = [existing]
    mesh_lower = {t.lower() for t in mesh}
    extra = [t for t in existing if t.lower() not in mesh_lower]
    merged = (mesh + extra)[:12]
    if merged and merged != existing:
        fm["subtopics"] = merged
        changes.append(f"subtopics: {len(mesh)} MeSH + {len(extra)} existing = {len(merged)} total")

    kf = fm.get("key_findings", [])
    if (not kf or kf == []) and art.get("abstract"):
        sentences = findings_from_abstract(art["abstract"])
        if sentences:
            fm["key_findings"] = sentences
            changes.append(f"key_findings: {len(sentences)} sentences from abstract (was empty)")

    fm["enrichment_status"] = "pubmed"

    return fm, changes


def read_note(path):
    """The note's text, or None (with an ERROR line) if it cannot be read. One
    bad file must not stop the others."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        log(f"  ERROR: cannot read {path.name}, skipped: {e}")
        return None


def enrich_file(filepath, dry_run=False, force=False):
    filepath = Path(filepath)
    log(f"\n{'[DRY RUN] ' if dry_run else ''}-- {filepath.name}")

    text = read_note(filepath)
    if text is None:
        return "failed"
    fm, body = parse_frontmatter(text)

    if not fm:
        log("  No frontmatter -- skipping")
        return "skipped"

    if fm.get("type") == "grant":
        log("  Grant file -- skipping PubMed lookup")
        return "skipped"

    _net["failed"] = False
    old_doi = fm.get("doi")
    art, strategy = find_pubmed_record(fm, filepath, body=body, force=force)

    if strategy == "already_enriched":
        return "skipped"

    if art is None and _net["failed"]:
        # Could not check is not "checked, nothing found". Leave the note
        # exactly as it is; the next run tries again.
        log("  PubMed lookup failed on a network error; note left unchanged")
        return "unchecked"

    if art is None:
        log(f"  No PubMed match ({strategy})")
        # Don't stamp `enrichment_status: failed` for papers where "no PubMed
        # match" is the expected state, not a failure:
        #   - papers already enriched by Tier 3 (status=llm)
        #   - in-press papers without a PMID — once published, a future cycle
        #     will find the PMID and stamp success. Stamping `failed` triggers
        #     a hash-changing frontmatter write every night, leading to a
        #     librarian re-flag and embedding-cost churn.
        if fm.get("enrichment_status") == "llm":
            if fm.get("doi") != old_doi and not dry_run:
                _write_note(filepath, write_frontmatter(fm, body))
            return "failed"
        if fm.get("status") == "in-press":
            log("  in-press paper without PMID — not stamping failed (will retry on next cycle)")
            return "failed"
        if dry_run:
            log("  [DRY RUN] Would set enrichment_status: failed")
            return "failed"
        fm["enrichment_status"] = "failed"
        _write_note(filepath, write_frontmatter(fm, body))
        log("  Set enrichment_status: failed")
        return "failed"

    log(f"  Match [{strategy}] PMID {art.get('pmid')}: {art.get('title', '')[:65]}")

    updated_fm, changes = merge_pubmed(fm, art)

    if not changes:
        log("  No changes needed")
        return "skipped"

    for c in changes:
        log(f"  + {c}")

    if dry_run:
        log("  [DRY RUN] Not written")
        return "skipped"

    _write_note(filepath, write_frontmatter(updated_fm, body))
    log("  Saved")
    return "enriched"


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", help=".md files to process")
    parser.add_argument("--all", action="store_true", help="All vault files missing PMID")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    parser.add_argument("--force", action="store_true", help="Re-fetch even if PMID already present")
    args = parser.parse_args()

    if args.all:
        targets = sorted(f for f in VAULT_DIR.glob("*.md") if not f.name.startswith("_"))
        if not args.force:
            def needs_enrichment(p):
                text = read_note(p)
                if text is None:
                    return False
                fm, _ = parse_frontmatter(text)
                # Skip preprint and in-review papers — handled by sibling scripts
                if fm.get("status") in ("preprint", "in-review"):
                    return False
                # Closed-access / non-indexed papers. A paper that is fully
                # integrated (LLM tags + key_findings written) and still has no
                # PMID is, in practice, a record PubMed does not index at all.
                # Retrying it re-stamps enrichment_status=failed every night,
                # forever, and every stamp changes the file hash (re-embed cost).
                # The check must sit here: the `not pmid` test below returns
                # True before enrichment_status is ever read, so flipping the
                # status by hand does not stop the retry. in-press papers are
                # excluded: they legitimately gain a PMID on publication.
                if (fm.get("integrated") and fm.get("key_findings")
                        and not fm.get("pmid")
                        and fm.get("status") != "in-press"):
                    return False
                if not fm.get("pmid"):
                    return True
                if fm.get("enrichment_status") == "failed":
                    return True
                return False
            targets = [f for f in targets if needs_enrichment(f)]
        log(f"Processing {len(targets)} files")
    elif args.files:
        targets = [Path(f) for f in args.files]
    else:
        parser.print_help()
        sys.exit(1)

    counts = {"enriched": 0, "skipped": 0, "failed": 0, "unchecked": 0}
    failed = []

    for f in targets:
        if not f.exists():
            log(f"Not found: {f}")
            counts["failed"] += 1
            continue
        try:
            result = enrich_file(f, dry_run=args.dry_run, force=args.force)
        except NoteNotWritten as e:
            log(f"  ERROR: {e}")
            result = "failed"
        counts[result] += 1
        if result == "failed":
            failed.append(f.name)

    log(f"\n{'='*60}")
    log(f"Enriched: {counts['enriched']} | Skipped: {counts['skipped']} | "
        f"Failed: {counts['failed']}")
    if failed:
        log(f"No match: {', '.join(failed)}")
    if counts["unchecked"]:
        log(f"WARNING: {counts['unchecked']} paper(s) could not be checked (network error); "
            f"notes unchanged, retried on the next run")


if __name__ == "__main__":
    main()
