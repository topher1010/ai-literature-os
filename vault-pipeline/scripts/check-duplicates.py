#!/usr/bin/env python3
"""
check-duplicates.py — Detect duplicate papers in the vault by PMID/DOI/title.

Builds a registry of all PMID and DOI values from existing vault files, then
checks one or more candidate files against that registry. Exits 0 if no
duplicates found, exits 1 if any duplicates are detected.

Designed for integration into sync-vault.sh to catch newly converted files
that duplicate an existing vault entry (e.g., the Endnote pipeline exported
the same paper twice under different filenames).

Usage:
    # Check a specific file against the vault
    python check-duplicates.py NEWFILE.md

    # Check all files (reports all duplicate pairs found in vault)
    python check-duplicates.py --all

    # Print registry stats only
    python check-duplicates.py --stats

    # Auto-resolve: keep the best copy, move the others out of the vault
    python check-duplicates.py --auto-resolve

    # Preview an auto-resolve; changes nothing
    python check-duplicates.py --auto-resolve --dry-run

Required env: VAULT_DIR. Optional: NAV_DIR (default: $VAULT_DIR/../nav).

Auto-resolve never deletes. The copies it removes from the vault are moved to
$NAV_DIR/removed-duplicates/, which must be outside VAULT_DIR; move a file back
to undo. Files are moved only when nothing contradicts that they are the same
paper. A group is reported as UNCERTAIN and left in place when two files in it
have different DOIs or different PMIDs, or when only the title matches and the
years are more than one apart or the author lists share no surname. Titles are
compared in full: two papers in a series can share a long opening.

Canonical-pick scoring (see pick_canonical) is metadata-driven:
has full text > PMID > full-text tier (fulltext_tier.py) > integrated >
word_count > filename length. Full text comes first so an abstract can never
replace it; when the full-text copy has no PMID, the PMID and the citation
fields it lacks are copied into it from the other copy. If the best-labelled
copy is only abstract-sized and another copy is much longer, the labels are
wrong somewhere and the group is reported as UNCERTAIN. The full-text tier sits
above word count so the ladder is monotonic: a verbose PDF copy can never evict
a cleaner publisher-html or JATS copy.
Filename length / file size are deliberately the *last* signal, so an
Endnote re-download with a longer junk filename can't outrank a properly
enriched canonical file.

Run it twice in a nightly pipeline: once right after conversion, and again
after PubMed/LLM enrichment. Papers that arrive as PDFs without a PMID get a
noisy Docling-extracted title at first; only after enrichment cleans the title
can a title match against an existing canonical copy succeed.
"""

import os
import re
import shutil
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

from fulltext_tier import fulltext_tier

VAULT_DIR = Path(os.environ.get("VAULT_DIR") or sys.exit("ERROR: VAULT_DIR not set in environment")).expanduser()
NAV_DIR = Path(os.environ.get("NAV_DIR") or VAULT_DIR.parent / "nav").expanduser()
REMOVED_DIR = NAV_DIR / "removed-duplicates"
FRONTMATTER_RE = re.compile(r'^---\s*\n(.*?)\n---', re.DOTALL)
# No abstract is this long (add-paper.py uses the same floor for full text).
FULL_TEXT_WORDS = 1000
CITATION_FIELDS = ("pmid", "pmcid", "doi", "title", "authors", "year", "journal",
                   "volume", "issue", "pages")


def parse_frontmatter(path: Path) -> dict:
    """Extract YAML frontmatter fields we care about without a full YAML parser."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}

    fm = {
        "pmid": None, "doi": None, "type": None, "title": None,
        "full_text": False, "enrichment_status": None, "integrated": None,
        "year": None, "authors": None,
    }
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip().strip('"').strip("'")
        if key not in fm:
            continue
        if key == "full_text":
            fm[key] = val.lower() in ("true", "yes", "1")
        else:
            fm[key] = val if val not in ("", "null", "~") else None

    body = text[m.end():]
    fm["body_word_count"] = len(body.split())
    return fm


def normalize_title(title: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace. The whole title is
    kept: papers in a series often differ only at the end."""
    t = title.lower()
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def normalize_doi(doi: str | None) -> str:
    """Lowercase, without a doi: or https://doi.org/ prefix."""
    return re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", (doi or "").strip().lower())


def surnames(authors: str | None) -> set[str]:
    """Last word of each name in a one-line authors list, accents stripped."""
    out = set()
    for name in (authors or "").strip("[] ").split(","):
        words = name.strip().strip("\"'").split()
        if not words:
            continue
        last = unicodedata.normalize("NFKD", words[-1].lower())
        last = re.sub(r"[^a-z]", "", last)
        if len(last) >= 3:
            out.add(last)
    return out


def identity_conflict(paths: list[Path], key_type: str) -> str | None:
    """Why the files in a duplicate group may be different papers, or None."""
    fms = [parse_frontmatter(p) for p in paths]
    dois = sorted({normalize_doi(fm.get("doi")) for fm in fms} - {""})
    if len(dois) > 1:
        return f"different DOIs: {', '.join(dois)}"
    pmids = sorted({fm.get("pmid") for fm in fms} - {None})
    if len(pmids) > 1:
        return f"different PMIDs: {', '.join(pmids)}"
    if key_type == "title":
        years = [int(fm["year"]) for fm in fms if str(fm.get("year") or "").isdigit()]
        if years and max(years) - min(years) > 1:
            return f"only the title matches, and the years differ: {min(years)}, {max(years)}"
        names = [s for s in (surnames(fm.get("authors")) for fm in fms) if s]
        if any(not (a & b) for i, a in enumerate(names) for b in names[i + 1:]):
            return "only the title matches, and the author lists share no surname"
    return None


def build_registry(exclude: set[Path] | None = None) -> dict:
    """Scan all .md files in vault (excluding _*.md and `exclude`).

    Returns nested dict:
        registry["pmid"][pmid_str]    = [Path, ...]
        registry["doi"][doi_str]      = [Path, ...]
        registry["title"][norm_title] = [(Path, has_pmid_bool), ...]
    """
    registry = {"pmid": {}, "doi": {}, "title": {}}
    exclude = exclude or set()

    for md in sorted(VAULT_DIR.glob("*.md")):
        if md.name.startswith("_") or md in exclude:
            continue
        fm = parse_frontmatter(md)

        if fm.get("type") == "grant":
            continue

        pmid = fm.get("pmid")
        doi = fm.get("doi")
        title = fm.get("title") or ""

        if pmid:
            registry["pmid"].setdefault(pmid, []).append(md)
        if doi:
            registry["doi"].setdefault(normalize_doi(doi), []).append(md)

        if title and len(title) > 20:
            nt = normalize_title(title)
            registry["title"].setdefault(nt, []).append((md, bool(pmid)))

    return registry


def check_file(candidate: Path, registry: dict) -> list[tuple[str, str, Path]]:
    """Check a single file against the registry.
    Returns list of (key_type, key_value, conflicting_path) tuples.
    """
    fm = parse_frontmatter(candidate)
    conflicts = []

    pmid = fm.get("pmid")
    if pmid and pmid in registry["pmid"]:
        for existing in registry["pmid"][pmid]:
            if existing != candidate:
                conflicts.append(("PMID", pmid, existing))

    doi = fm.get("doi")
    if doi:
        doi_lower = normalize_doi(doi)
        if doi_lower in registry["doi"]:
            for existing in registry["doi"][doi_lower]:
                if existing != candidate:
                    already_flagged = any(c[2] == existing for c in conflicts)
                    if not already_flagged:
                        conflicts.append(("DOI", doi, existing))

    return conflicts


def find_all_duplicates(registry: dict) -> list[tuple[str, str, list[Path]]]:
    """Find all groups in the registry that have more than one file."""
    dupes = []
    seen_paths: set[Path] = set()

    for pmid, paths in registry["pmid"].items():
        if len(paths) > 1:
            dupes.append(("PMID", pmid, paths))
            seen_paths.update(paths)

    for doi, paths in registry["doi"].items():
        if len(paths) > 1:
            if not all(p in seen_paths for p in paths):
                dupes.append(("DOI", doi, paths))
                seen_paths.update(paths)

    for nt, entries in registry["title"].items():
        if len(entries) < 2:
            continue
        paths = [p for p, _ in entries]
        if all(p in seen_paths for p in paths):
            continue
        has_pmid = [p for p, has in entries if has]
        no_pmid = [p for p, has in entries if not has]
        if has_pmid and no_pmid:
            dupes.append(("title", nt[:50], paths))
            seen_paths.update(paths)

    return dupes


def print_stats(registry: dict):
    pmid_count = sum(1 for paths in registry["pmid"].values() if len(paths) == 1)
    doi_count = sum(1 for paths in registry["doi"].values() if len(paths) == 1)
    pmid_dupes = sum(1 for paths in registry["pmid"].values() if len(paths) > 1)
    doi_dupes = sum(1 for paths in registry["doi"].values() if len(paths) > 1)
    title_dupes = sum(
        1 for entries in registry["title"].values()
        if len(entries) > 1 and any(h for _, h in entries) and any(not h for _, h in entries)
    )
    total = len([f for f in VAULT_DIR.glob("*.md") if not f.name.startswith("_")])
    print(f"Registry stats ({datetime.now().strftime('%Y-%m-%d %H:%M')}):")
    print(f"  Vault files:        {total}")
    print(f"  Unique PMIDs:       {pmid_count}")
    print(f"  Unique DOIs:        {doi_count}")
    print(f"  PMID conflicts:     {pmid_dupes}")
    print(f"  DOI-only conflicts: {doi_dupes}")
    print(f"  Title conflicts:    {title_dupes}")


def pick_canonical(paths: list[Path]) -> tuple[Path, list[Path], str]:
    """Given a list of duplicate vault files, pick the best one to keep.

    Scoring tuple (sorted desc):
      (has_full_text, pmid_present, fulltext_tier, integrated, word_count, filename_len)

    has_full_text sits above the PMID: a missing PMID can be copied over (see
    carry_citation), a missing body cannot.

    fulltext_tier: JATS/XML(3) > publisher-html(2) > PDF/text(1) > none(0).
    It sits *above* word count so a verbose PDF/Docling copy can never evict
    a cleaner publisher-html or JATS copy, and JATS still beats publisher-html.

    Returns (keep, delete_list, signal_summary).
    """
    def score(p: Path) -> tuple:
        fm = parse_frontmatter(p)
        pmid_ok = bool(fm.get("pmid"))
        if pmid_ok:
            try:
                pmid_ok = int(fm["pmid"]) > 0
            except (TypeError, ValueError):
                pmid_ok = False
        integrated = bool(fm.get("integrated"))
        word_count = int(fm.get("body_word_count") or 0)
        tier = fulltext_tier(fm)
        return (
            int(tier > 0 and fm.get("enrichment_status") != "abstract-only"),
            int(pmid_ok),
            tier,
            int(integrated),
            word_count,
            len(p.stem),
        )

    scored = [(p, score(p)) for p in paths]
    scored.sort(key=lambda t: t[1], reverse=True)
    keep_p, keep_score = scored[0]
    losers = [p for p, _ in scored[1:]]

    labels = ("full_text", "pmid", "fulltext_tier", "integrated", "word_count", "filename_len")
    runner_score = scored[1][1] if len(scored) > 1 else (0,) * len(labels)
    tie_break = "all-equal"
    for label, k, r in zip(labels, keep_score, runner_score):
        if k != r:
            tie_break = f"{label}={k}>{r}"
            break
    return keep_p, losers, tie_break


def keep_conflict(keep: Path, losers: list[Path], key_type: str) -> str | None:
    """Why keeping `keep` could lose something, or None."""
    fm = parse_frontmatter(keep)
    words = fm.get("body_word_count") or 0
    for p in losers:
        other = parse_frontmatter(p)
        other_words = other.get("body_word_count") or 0
        if words < FULL_TEXT_WORDS <= other_words and other_words >= 3 * words:
            return (f"{keep.name} ranks higher but has only {words} words, "
                    f"{p.name} has {other_words}; check which one holds the full text")
        if key_type == "title" and other.get("pmid") and not fm.get("pmid") \
                and not (surnames(fm.get("authors")) & surnames(other.get("authors"))):
            return (f"only the title matches, and no shared author confirms that PMID {other['pmid']} "
                    f"belongs to {keep.name}")
    return None


def frontmatter_block(fm_text: str, key: str) -> str | None:
    """The raw line(s) of one field, or None when it is absent or empty."""
    m = re.search(rf"^{key}:[ \t]*(.*(?:\n(?:[ \t]+|- ).*)*)", fm_text, re.MULTILINE)
    return m.group(0) if m and m.group(1).strip() not in ("", '""', "''", "[]", "null", "~") else None


def carry_citation(keep: Path, source: Path) -> list[str]:
    """Fill the citation fields that `keep` lacks from `source`, whose PMID it
    is about to take over. Fields that `keep` already has are not touched."""
    text = keep.read_text(encoding="utf-8")
    m = FRONTMATTER_RE.match(text)
    src = FRONTMATTER_RE.match(source.read_text(encoding="utf-8"))
    fm, carried = m.group(1), []

    def put(key: str, block: str) -> None:
        nonlocal fm
        fm = re.sub(rf"^{key}:.*(?:\n(?:[ \t]+|- ).*)*\n?", "", fm, flags=re.MULTILINE).rstrip("\n")
        fm += "\n" + block

    for key in CITATION_FIELDS:
        block = frontmatter_block(src.group(1), key)
        if block and not frontmatter_block(fm, key):
            put(key, block)
            carried.append(key)
    # "failed" means PubMed had no match, which is no longer true.
    status = frontmatter_block(fm, "enrichment_status")
    if status is None or status.split(":", 1)[1].strip() == "failed":
        put("enrichment_status", "enrichment_status: pubmed")
    keep.write_text("---\n" + fm + "\n---" + text[m.end():], encoding="utf-8")
    return carried


def move_out(victim: Path) -> Path:
    """Move a vault file to REMOVED_DIR and return where it is now. Never
    overwrites: a different file with the same name gets a -2, -3, ... suffix.
    An identical copy already there is reused, so a PDF that is converted again
    every night does not pile up copies."""
    REMOVED_DIR.mkdir(parents=True, exist_ok=True)
    dest, n = REMOVED_DIR / victim.name, 1
    while dest.exists():
        if dest.read_bytes() == victim.read_bytes():
            victim.unlink()
            return dest
        n += 1
        dest = REMOVED_DIR / f"{victim.stem}-{n}{victim.suffix}"
    shutil.move(str(victim), str(dest))
    return dest


def auto_resolve_duplicates(registry: dict, dry_run: bool = False) -> int:
    """Move duplicate vault files to REMOVED_DIR, keeping the best copy.
    Groups that may hold different papers are reported and left alone.
    Returns the number of files moved."""
    dupes = find_all_duplicates(registry)
    if not dupes:
        print("No duplicates to resolve.")
        return 0

    moved: set[Path] = set()
    uncertain = 0
    for key_type, key_val, paths in dupes:
        # A file can be in two groups (say, one PMID and one DOI match).
        paths = [p for p in paths if p not in moved]
        if len(paths) < 2:
            continue
        reason = identity_conflict(paths, key_type)
        if not reason:
            keep, losers, tie_break = pick_canonical(paths)
            reason = keep_conflict(keep, losers, key_type)
        if reason:
            uncertain += 1
            print(f"  UNCERTAIN DUPLICATE, left in place: {', '.join(p.name for p in paths)}  "
                  f"(matched by {key_type}={key_val}; {reason})")
            continue
        if not parse_frontmatter(keep).get("pmid"):
            source = next((p for p in losers if parse_frontmatter(p).get("pmid")), None)
            if source and dry_run:
                print(f"  WOULD COPY the PMID and missing citation fields: {source.name} -> {keep.name}")
            elif source:
                print(f"  COPIED {', '.join(carry_citation(keep, source))}: {source.name} -> {keep.name}")
        for victim in losers:
            why = f"keeping {keep.name}, matched by {key_type}={key_val}, tie-break: {tie_break}"
            if dry_run:
                print(f"  WOULD MOVE DUPLICATE: {victim.name} -> {REMOVED_DIR}  ({why})")
            else:
                print(f"  MOVED DUPLICATE: {victim.name} -> {move_out(victim)}  ({why})")
            moved.add(victim)

    if uncertain:
        print(f"{uncertain} uncertain duplicate group(s) need your decision; nothing in them was moved.")
    if not dry_run and moved:
        print(f"Resolved {len(moved)} duplicate(s).")
    return 0 if dry_run else len(moved)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Detect duplicate papers in the vault")
    parser.add_argument("files", nargs="*", type=Path, help="Files to check")
    parser.add_argument("--all", action="store_true", help="Report all duplicates in vault")
    parser.add_argument("--stats", action="store_true", help="Print registry statistics")
    parser.add_argument("--auto-resolve", action="store_true",
                        help="Move duplicates to $NAV_DIR/removed-duplicates, keeping the best copy")
    parser.add_argument("--dry-run", action="store_true",
                        help="With --auto-resolve: report what would happen, change nothing")
    args = parser.parse_args()

    if args.stats:
        registry = build_registry()
        print_stats(registry)
        return 0

    if args.auto_resolve:
        if REMOVED_DIR.resolve().is_relative_to(VAULT_DIR.resolve()):
            print(f"ERROR: {REMOVED_DIR} is inside VAULT_DIR; set NAV_DIR to a folder outside the vault. "
                  f"Nothing was moved.", file=sys.stderr)
            return 2
        registry = build_registry()
        print_stats(registry)
        auto_resolve_duplicates(registry, dry_run=args.dry_run)
        return 0

    if args.all:
        registry = build_registry()
        print_stats(registry)
        dupes = find_all_duplicates(registry)
        if not dupes:
            print("\nNo duplicates found.")
            return 0
        print(f"\n{len(dupes)} duplicate group(s) found:")
        for key_type, key_val, paths in dupes:
            print(f"\n  {key_type}: {key_val}")
            for p in paths:
                fm = parse_frontmatter(p)
                title = (fm.get("title") or "")[:60]
                print(f"    {p.name}  [{title}]")
        return 1

    if not args.files:
        parser.print_help()
        return 0

    candidates = [Path(f) for f in args.files]
    missing = [f for f in candidates if not f.exists()]
    if missing:
        for f in missing:
            print(f"ERROR: File not found: {f}", file=sys.stderr)
        return 2

    registry = build_registry(exclude=set(candidates))

    found_any = False
    for candidate in candidates:
        conflicts = check_file(candidate, registry)
        if conflicts:
            found_any = True
            fm = parse_frontmatter(candidate)
            title = (fm.get("title") or candidate.stem)[:60]
            print(f"DUPLICATE: {candidate.name}")
            print(f"  Title: {title}")
            for key_type, key_val, existing in conflicts:
                print(f"  {key_type} {key_val} already in: {existing.name}")
        else:
            print(f"OK: {candidate.name}")

    return 1 if found_any else 0


if __name__ == "__main__":
    sys.exit(main())
