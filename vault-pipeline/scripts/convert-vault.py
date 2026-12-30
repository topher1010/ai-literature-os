#!/usr/bin/env python3
"""
convert-vault.py — Convert PDFs and DOCX files into vault markdown.

Reads from $SOURCE_DIR (read-only as far as this script is concerned), converts
to flat markdown in $VAULT_DIR, and maintains a manifest at $NAV_DIR/_manifest.json.

PDF conversion:
  Primary  — Docling (CPU; runs with --no-ocr by default)
  Fallback — pdftotext (poppler-utils) for PDFs Docling can't handle
DOCX conversion:
  Pandoc

Idempotent on re-runs: the manifest tracks already-converted sources, and a PDF
of a paper that is already in the vault with full text is skipped.

Which paper a PDF belongs to: a DOI printed on its first two pages is only a
hint, because a commentary prints the DOI of the article it discusses. A PDF
fills or is matched to a note only if that note's title or authors are on its
first pages and the note's text is in it (see same_paper). Otherwise it becomes
a note of its own and the log has a WARNING. A correction, retraction notice,
comment, reply or supplement never fills or is taken for the paper it is about,
and the DOI printed in it is not written into its note.

A PDF counts as converted only from 200 real words: image markers do not count,
and a line that is on every page counts once. A scan gives neither a note nor a
new text for one; the log has an ERROR and it is tried again when it changes.

What the manifest says about a file (skip it, its DOI, its note) holds only as
long as its content is the same (sha256). A different PDF under an old name is a
new document, and the note of the old one stays as it is.

Two files with the same name in different subfolders both get a note (name.md,
name-2.md). Exit code: 1 if any file could not be converted.

Usage:
    python convert-vault.py
    python convert-vault.py --dry-run

Required env: VAULT_DIR, SOURCE_DIR.
Optional env: NAV_DIR (default: $VAULT_DIR/../nav),
              LOG_DIR (default: ${XDG_STATE_HOME:-~/.local/state}/ai-literature-os/logs),
              DOCLING_BIN (default: docling on PATH).
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

# The /add-papers skill loads this file by path, so its folder may not be on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from note_fields import NOTICE_TYPES, normalize_doi, notice_kind, parse_fields, surnames  # noqa: E402
from safe_write import NoteNotWritten, create_note as _create_note, replace_body as _replace_body  # noqa: E402
from text_compare import keeps_content, report_left_alone, share_found, text_runs  # noqa: E402

# --- CONFIGURATION ---


def _env_path(name: str, required: bool = True, default: Path | None = None) -> Path | None:
    v = os.environ.get(name)
    if v:
        return Path(v).expanduser()
    if default is not None:
        return default
    if required:
        sys.exit(f"ERROR: {name} not set in environment")
    return None


SOURCE_DIR = _env_path("SOURCE_DIR")
assert SOURCE_DIR is not None
VAULT_DIR = _env_path("VAULT_DIR")
assert VAULT_DIR is not None
NAV_DIR = _env_path("NAV_DIR", default=VAULT_DIR.parent / "nav")
LOG_DIR = _env_path("LOG_DIR", default=Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ai-literature-os/logs")
DOCLING_BIN = os.environ.get("DOCLING_BIN", "docling")

MANIFEST_FILE = NAV_DIR / "_manifest.json"
LOG_FILE = LOG_DIR / "convert-vault.log"

PDF_EXTENSIONS = {".pdf"}
DOCX_EXTENSIONS = {".docx", ".doc"}

# A PDF with fewer real words (see real_words) was not converted: a scan, usually
MIN_WORD_COUNT = 200

# ... unless it says that it is a correction, a retraction notice or a comment
MIN_NOTICE_WORDS = 50

# A note without a full_text label counts as full text from this many words
FULL_TEXT_WORDS = 1000


def log(msg):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] {msg}"
    print(line)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_manifest():
    if MANIFEST_FILE.exists():
        with open(MANIFEST_FILE) as f:
            return json.load(f)
    return {}


def save_manifest(manifest):
    NAV_DIR.mkdir(parents=True, exist_ok=True)
    with open(MANIFEST_FILE, "w") as f:
        json.dump(manifest, f, indent=2, default=str)


def sanitize_filename(name):
    """Create a clean filename from the original, preserving readability."""
    stem = Path(name).stem
    clean = re.sub(r'[^\w\s\-\.]', '', stem)
    clean = re.sub(r'[\s_]+', '_', clean).strip('_')
    return clean


def real_words(text):
    """The number of words, without image markers and with repeated lines counted
    once. A scan gives a marker per page and often the same download notice on
    every page, which together can be more words than an abstract."""
    text = re.sub(r"<!--.*?-->|!\[[^\]]*\]\([^)]*\)", " ", text, flags=re.DOTALL)
    return len(" ".join(dict.fromkeys(line.strip() for line in text.splitlines())).split())


def convert_file(source_path, output_path):
    """Convert a PDF or DOCX. Returns (method, quality): method None if there is
    no result, quality "too short" if a PDF gave too little text to be one."""
    if source_path.suffix.lower() not in PDF_EXTENSIONS:
        return ("pandoc", "ok") if convert_docx_with_pandoc(source_path, output_path) and output_path.exists() else (None, "failed")
    best = (None, "failed")
    for method, convert in (("docling", convert_pdf_with_docling), ("pdftotext", convert_pdf_with_pdftotext)):
        if convert(source_path, output_path) and output_path.exists():
            words = real_words(output_path.read_text(encoding="utf-8", errors="replace"))
            if words >= MIN_WORD_COUNT:
                return method, "high" if method == "docling" else "ok"
            log(f"  Only {words} words of text from {method}")
            best = (method, "too short")
        if method == "docling":
            log("  Docling failed, trying pdftotext fallback...")
    return best


def convert_pdf_with_docling(source_path, output_path):
    """Convert PDF to Markdown using Docling CLI."""
    # A folder of its own for each file: what a failed run leaves behind must
    # never be taken for the text of the next paper.
    with tempfile.TemporaryDirectory(prefix="docling-") as temp_dir:
        cmd = [
            DOCLING_BIN,
            "--output", temp_dir,
            "--to", "md",
            "--image-export-mode", "placeholder",
            "--no-ocr",
            str(source_path),
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            log("  Timeout (>10 min)")
            return False
        except OSError as e:
            log(f"  Exception: {e}")
            return False
        if result.returncode != 0:
            log(f"  Docling error: {result.stderr[:500]}")
            return False
        candidates = list(Path(temp_dir).rglob("*.md"))
        if not candidates or not candidates[0].read_text(encoding="utf-8", errors="replace").strip():
            # A scan without OCR gives an empty file and exit code 0.
            log("  No text in the Docling output")
            return False
        shutil.move(str(candidates[0]), str(output_path))
        return True


def convert_pdf_with_pdftotext(source_path, output_path):
    """Fallback PDF converter using pdftotext (poppler-utils)."""
    try:
        result = subprocess.run(
            ["pdftotext", str(source_path), "-"],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0 or not result.stdout.strip():
            log(f"  pdftotext error or empty output")
            return False
        output_path.write_text(result.stdout, encoding="utf-8")
        return True
    except FileNotFoundError:
        log(f"  pdftotext not found (install poppler-utils)")
        return False
    except subprocess.TimeoutExpired:
        log(f"  pdftotext timeout")
        return False
    except Exception as e:
        log(f"  pdftotext exception: {e}")
        return False


def convert_docx_with_pandoc(source_path, output_path):
    """Convert DOCX to Markdown using Pandoc."""
    try:
        cmd = ["pandoc", str(source_path), "-f", "docx", "-t", "markdown",
               "--wrap=none", "-o", str(output_path)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            log(f"  Pandoc error: {result.stderr[:500]}")
            return False
        return output_path.exists()
    except subprocess.TimeoutExpired:
        log(f"  Pandoc timeout (>2 min)")
        return False
    except Exception as e:
        log(f"  Exception: {e}")
        return False


def extract_metadata(content, not_dois=()):
    """Extract conservative metadata from converted markdown content.

    Strategy: only extract what we can identify reliably. Title and authors
    are left empty — PubMed enrichment (enrich-paper.py) is the authoritative
    source. Docling is good at converting content but bad at identifying
    which line is the title. `not_dois` are DOIs known to belong to other papers.
    A document that says it is a correction, a comment or a supplement gets that
    as its type and no DOI: the one printed in it is usually the other paper's.
    """
    metadata = {"word_count": real_words(content)}
    kind = notice_kind(content)
    if kind:
        metadata["type"] = kind
        return metadata

    doi_match = re.search(r'(10\.\d{4,}/[^\s]+)', join_dois(content[:5000]))
    if doi_match and normalize_doi(doi_match.group(1).rstrip(".,;)")) not in not_dois:
        metadata["doi"] = doi_match.group(1).rstrip(".,;)")

    return metadata


def generate_stub_frontmatter(source_stem, metadata):
    """Generate a minimal YAML frontmatter stub for a newly converted paper.

    Only populates fields we're confident about: year from filename, DOI from
    regex. Title and authors are left empty — enrich-paper.py fills them
    from PubMed or enrich-llm.py fills them via LLM.
    """
    m = re.search(r'(19|20)\d{2}', source_stem)
    year = m.group() if m else ""

    stem_lower = source_stem.lower()
    doc_type = metadata.get("type") or ("review" if "review" in stem_lower else "primary")

    doi = metadata.get("doi", "")

    stub = f'''\
---
pmid: ""
title: ""
authors: []
year: {year}
journal: ""
doi: "{doi}"
type: {doc_type}
full_text: true
subtopics: []
key_findings: []
related_papers: []
---
'''
    return stub


def read_note(path):
    """What the converter needs to know about a note, or None.

    `has_full_text`: the label says so and the status is not abstract-only, or
    there is no label but the text is far too long for an abstract. An
    abstract-only note is not full text: a matching PDF should fill it."""
    text = path.read_text(encoding="utf-8", errors="replace")
    m = re.match(r'^---\n(.*?)\n---', text, re.DOTALL)
    if not m:
        return None
    fields, body = parse_fields(m.group(1)), text[m.end():]
    labelled = re.search(r'^full_text:[ \t]*\S', m.group(1), re.MULTILINE)
    full = fields["full_text"] if labelled else len(body.split()) >= FULL_TEXT_WORDS
    return {"path": path, "fields": fields, "body": body,
            "has_full_text": full and fields["enrichment_status"] != "abstract-only"}


def build_vault_doi_index():
    """{doi: read_note()} for every note in the vault that has a DOI."""
    index = {}
    for md in sorted(VAULT_DIR.glob("*.md")):
        if not md.name.startswith("_"):
            try:
                note = read_note(md)
            except OSError:
                continue
            if note and note["fields"]["doi"]:
                index[note["fields"]["doi"]] = note
    return index


def document_text(path):
    """The text of a PDF or DOCX, quickly and without layout, or ''."""
    cmd = ["pdftotext", str(path), "-"] if path.suffix.lower() in PDF_EXTENSIONS \
        else ["pandoc", str(path), "-f", "docx", "-t", "plain", "--wrap=none"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def join_dois(text):
    """PLOS sets its DOIs with room to break: "10.1371/journal. pone.0123456"."""
    return re.sub(r"(10\.1371/journal)\s*\.\s*(p\w{3})\s*\.\s*(\d{7})", r"\1.\2.\3", text)


def printed_dois(text):
    """Every DOI on the first two pages, in order."""
    found = re.findall(r'10\.\d{4,}/[^\s"<>]+', join_dois("".join(text.split("\f")[:2])[:20000]))
    return list(dict.fromkeys(normalize_doi(d.rstrip(".,;)]")) for d in found))


def same_paper(note, text):
    """Why a document is not the paper of this note, or None if it is.

    The note's title, or most of its authors, must be on the first pages. A
    commentary can print both, in a reference, so the note's abstract or text
    must be in the document as well, when there is enough of it to compare. A
    document that calls itself a correction, a comment or a supplement is never
    the paper."""
    fields, first = note["fields"], " ".join(text.split()[:1500])
    title, names = fields["title"] or "", surnames(fields["authors"])
    kind = notice_kind(text)
    if kind and not notice_kind(title) and fields["type"] not in NOTICE_TYPES:
        return f"it is a {kind}"
    title_there = len(title) > 20 and share_found(title, text_runs(first)) >= 0.7
    there = names & surnames(re.findall(r"[^\W\d_]+", first))
    if not title_there and not (names and len(there) >= max(min(2, len(names)), len(names) / 2)):
        return "its first pages show neither the title nor the authors of that paper"
    body = re.split(r"(?m)^## ", note["body"].split("## Abstract", 1)[-1])[0] if "## Abstract" in note["body"] else note["body"]
    if len(body.split()) >= 40 and share_found(body, text_runs(text)) < 0.4 \
            and share_found(text, text_runs(note["body"])) < 0.4:
        return "its text does not match that paper"
    return None


def upgrade_stub_with_pdf(stub_path, pdf_path):
    """Convert a PDF and merge its body into an existing abstract-only stub.

    Preserves the stub's PubMed-sourced frontmatter, replaces the body with
    Docling output, and flips full_text/enrichment_status. Returns
    (success, method, quality).
    """
    tmp_md = stub_path.parent / f"_pdf_upgrade_tmp_{os.getpid()}.md"
    try:
        method, quality = convert_file(Path(pdf_path), tmp_md)
        if not method:
            return False, "unknown", "failed"
        new_body = tmp_md.read_text(encoding="utf-8", errors="replace")
        new_body = re.sub(r'^---\n.*?\n---\n+', '', new_body, count=1, flags=re.DOTALL)
        word_count = real_words(new_body)

        existing = stub_path.read_text(encoding="utf-8", errors="replace")
        fm_match = re.match(r'^(---\n.*?\n---\n)', existing, re.DOTALL)
        if not fm_match:
            log(f"  WARNING: stub {stub_path.name} has no frontmatter — aborting merge")
            return False, method, quality
        fm_block = fm_match.group(1)

        fm_block, n = re.subn(r'^full_text:.*$', 'full_text: true', fm_block, count=1, flags=re.MULTILINE)
        if not n:
            fm_block = fm_block[:-len("---\n")] + "full_text: true\n---\n"
        if re.search(r'^enrichment_status:', fm_block, re.MULTILINE):
            fm_block = re.sub(
                r'^enrichment_status:\s*\S+',
                'enrichment_status: pubmed',
                fm_block, count=1, flags=re.MULTILINE,
            )

        old_count = real_words(existing[fm_match.end():])
        if word_count < MIN_WORD_COUNT or word_count <= old_count:
            log(f"  ERROR: {Path(pdf_path).name} gave only {word_count} words, so {stub_path.name} "
                f"({old_count} words) was not replaced. Is it a scan, or a supplement?")
            return False, method, "too short"
        if not keeps_content(existing[fm_match.end():], new_body, stub_path.name, log,
                             more=lambda: document_text(Path(pdf_path))):
            return False, method, "kept"
        _replace_body(stub_path, fm_block + "\n" + new_body, log)
        return True, method, quality
    finally:
        tmp_md.unlink(missing_ok=True)


def main():
    dry_run = "--dry-run" in sys.argv

    log("=== convert-vault.py started ===")

    if not SOURCE_DIR.exists():
        log(f"ERROR: Source directory not found: {SOURCE_DIR}")
        sys.exit(1)

    if not dry_run:
        VAULT_DIR.mkdir(parents=True, exist_ok=True)

    manifest = load_manifest()
    vault_dois = build_vault_doi_index()
    log(f"Vault DOI index: {len(vault_dois)} DOIs "
        f"({sum(1 for v in vault_dois.values() if not v['has_full_text'])} abstract-only stubs)")

    # Suffixes in any capitals: scanners and Windows programs write .PDF.
    source_files = sorted(p for p in SOURCE_DIR.rglob("*")
                          if p.suffix.lower() in PDF_EXTENSIONS | DOCX_EXTENSIONS and p.is_file())
    log(f"Found {len(source_files)} source files in {SOURCE_DIR}")
    keys = {str(p.relative_to(SOURCE_DIR)): p for p in source_files}

    # Which source each converted note came from.
    owners = {Path(e["output_path"]).name: key for key, e in manifest.items()
              if key in keys and e.get("output_path")}
    counts = {"converted": 0, "skipped": 0, "failed": 0}
    for key, source_path in keys.items():
        counts[convert_source(key, source_path, keys, manifest, owners, vault_dois, dry_run)] += 1

    if not dry_run:
        save_manifest(manifest)

    report_left_alone(log)
    log(f"=== Done: {counts['converted']} converted, {counts['skipped']} skipped, {counts['failed']} failed ===")
    log(f"Total in vault (manifest): {len(manifest)} entries")
    if counts["failed"]:
        sys.exit(1)


def fingerprint(path):
    """What identifies the content of a source file. Size and time are only there
    to avoid reading every PDF every night."""
    stat = path.stat()
    return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "file_size_bytes": stat.st_size, "modified_ns": stat.st_mtime_ns}


def same_file(entry, path):
    """Whether a source is the file that its manifest entry is about. An entry
    from before checksums were kept can only be told by its size, if it has one;
    it gets the checksum now."""
    stat = path.stat()
    if entry.get("sha256") and (entry.get("file_size_bytes"), entry.get("modified_ns")) == (stat.st_size, stat.st_mtime_ns):
        return True
    now = fingerprint(path)
    same = entry["sha256"] == now["sha256"] if entry.get("sha256") else entry.get("file_size_bytes") in (None, stat.st_size)
    if same:
        entry.update(now)
    return same


def convert_source(key, source_path, keys, manifest, owners, vault_dois, dry_run):
    """Handle one PDF or DOCX. Returns 'converted', 'skipped' or 'failed'."""
    entry = manifest.get(key, {})
    changed = bool(entry) and not same_file(entry, source_path)
    if changed:
        log(f"  {key} is not the file it was before; it is treated as a new document")
        entry = {}
        if not dry_run:
            manifest.pop(key)
        for name in [n for n, owner in owners.items() if owner == key]:
            del owners[name]
    known_doi = ""
    if entry.get("skip"):
        dup_of = entry.get("duplicate_of", "")
        note = None
        if dup_of.startswith("DOI:"):
            known_doi = normalize_doi(dup_of[4:])
            note = vault_dois.get(known_doi)
        # Look again if the note has lost its full text, or if this was decided
        # on the DOI alone, before titles and authors were compared.
        if not note or (note["has_full_text"] and entry.get("confirmed")):
            log(f"  Skipping (duplicate of {dup_of or '?'}): {source_path.name}")
            return "skipped"
    elif entry.get("too_short") or entry.get("too_short_for"):
        log(f"  WARNING: {source_path.name} still has too little text"
            + (f" to fill {entry['too_short_for']}" if entry.get("too_short_for") else "") + "; not used")
        return "skipped"
    elif entry and Path(entry.get("output_path", "")).is_file():
        return "skipped"

    text = document_text(source_path)
    record = {"source_file": source_path.name, "source_path": key, "converted_date": datetime.now().isoformat(),
              **fingerprint(source_path)}

    # Is it a paper that the vault already has?
    not_dois = []
    for doi in dict.fromkeys([known_doi, *printed_dois(text)]):
        note = vault_dois.get(doi)
        if not note:
            continue
        why_not = same_paper(note, text)
        if why_not:
            not_dois.append(doi)
            log(f"  WARNING: {source_path.name} prints DOI {doi} ({note['path'].name}), but {why_not}. "
                f"Not matched; it is kept as a separate paper.")
            continue
        if note["has_full_text"]:
            log(f"  Skipping (DOI {doi} already has full text): {source_path.name}")
            manifest[key] = {**record, "skip": True, "duplicate_of": f"DOI:{doi}", "confirmed": True}
            return "skipped"
        return fill_note(note, text, source_path, record, manifest, key, dry_run, doi)

    # A name that is taken: by this paper, or by another one with the same name?
    stem = sanitize_filename(source_path.name)
    output_md, n = VAULT_DIR / f"{stem}.md", 1
    while output_md.exists() or output_md.name in owners:
        owner = keys.get(owners.get(output_md.name))
        if owner:
            if owner.with_suffix("") == source_path.with_suffix(""):
                log(f"  Skipping (the same document as {owner.name}): {source_path.name}")
                return "skipped"
            if owner.stat().st_size == source_path.stat().st_size and owner.read_bytes() == source_path.read_bytes():
                log(f"  Skipping (identical to {owner.relative_to(SOURCE_DIR)}): {key}")
                return "skipped"
        else:
            note = read_note(output_md)
            fields = note["fields"] if note else {}
            unnamed = note and not (fields["title"] or fields["authors"])
            if changed and (note is None or unnamed):   # the note of the file that had this name
                its_own = note is not None and share_found(text, text_runs(note["body"])) >= 0.4
            else:
                its_own = note is None or unnamed or same_paper(note, text) is None
            if its_own:
                # Its own note, from before there was a manifest, or a note made for it.
                if note and not note["has_full_text"]:
                    return fill_note(note, text, source_path, record, manifest, key, dry_run)
                log(f"  Skipping (its note {output_md.name} already exists): {source_path.name}")
                if changed and not dry_run:
                    manifest[key] = {**record, "output_file": output_md.name, "output_path": str(output_md)}
                return "skipped"
        n += 1
        output_md = VAULT_DIR / f"{stem}-{n}.md"
    if n > 1:
        log(f"  {stem}.md belongs to another file; {key} becomes {output_md.name}")
    owners[output_md.name] = key

    log(f"Converting: {source_path.name}")
    if dry_run:
        log(f"  [DRY RUN] Would convert to: {output_md.name}")
        return "converted"

    # To a temporary file: the vault changes only once the result is known to be usable.
    tmp_md = VAULT_DIR / f"_convert_tmp_{os.getpid()}.md"
    try:
        method, quality = convert_file(source_path, tmp_md)
        content = tmp_md.read_text(encoding="utf-8", errors="replace") if method else ""
    finally:
        tmp_md.unlink(missing_ok=True)
    if not method:
        log(f"  ERROR: could not convert {key}")
        return "failed"
    if quality == "too short" and notice_kind(content) and real_words(content) >= MIN_NOTICE_WORDS:
        quality = "low"   # a correction can be two sentences long
    if quality == "too short":
        log(f"  ERROR: {key} gave only {real_words(content)} words of text and gets no note. Is it a scan? "
            f"It is not tried again until the file changes.")
        manifest[key] = {**record, "too_short": True}
        return "failed"

    metadata = extract_metadata(content, not_dois)
    if metadata["word_count"] < MIN_WORD_COUNT:
        quality = "low"
        log(f"  WARNING: Low word count ({metadata['word_count']} words) — may need manual review")
    if metadata.get("type"):
        log(f"  It is a {metadata['type']}. The DOI printed in it may be that of the paper it is about, so its note gets none.")
    if not content.startswith("---"):
        content = generate_stub_frontmatter(source_path.stem, metadata) + "\n" + content
    _create_note(output_md, content)

    manifest[key] = {
        **record,
        "output_file": output_md.name,
        "output_path": str(output_md),
        "file_type": source_path.suffix.lower(),
        "conversion_method": method,
        "conversion_quality": quality,
        **metadata,
    }
    log(f"  OK: {output_md.name} ({metadata.get('word_count', '?')} words)")
    return "converted"


def fill_note(note, text, source_path, record, manifest, key, dry_run, doi=""):
    """Give a note without full text the text of its PDF or DOCX."""
    path = note["path"]
    unhyphenated = re.sub(r"-\s*\n\s*", "", text)
    if text and not keeps_content(note["body"], text, path.name, log, more=lambda: unhyphenated):
        return "skipped"   # checked before the slow conversion; asked again next time
    log(f"Upgrading abstract-only stub with PDF: {source_path.name} → {path.name}")
    if dry_run:
        log(f"  [DRY RUN] Would merge Docling output into {path.name}")
        return "converted"
    try:
        ok, method, quality = upgrade_stub_with_pdf(path, source_path)
    except NoteNotWritten as e:
        log(f"  ERROR: {e}")
        ok, quality = False, ""
    if quality == "kept":
        return "skipped"
    if not ok:
        log(f"  ERROR: {path.name} was not filled from {source_path.name}")
        if quality == "too short":   # remembered, or it would be converted again every night
            manifest[key] = {**record, "too_short_for": path.name}
        return "failed"
    note["has_full_text"] = True
    manifest[key] = {
        **record,
        "output_file": path.name,
        "output_path": str(path),
        "file_type": source_path.suffix.lower(),
        "conversion_method": method,
        "conversion_quality": quality,
        "upgraded_stub": True,
        "doi": doi,
    }
    log(f"  OK: upgraded {path.name} (method={method}, quality={quality})")
    return "converted"


if __name__ == "__main__":
    main()
