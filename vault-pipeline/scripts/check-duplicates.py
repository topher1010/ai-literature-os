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

    # Move them even if they are an unusually large share of the vault
    python check-duplicates.py --auto-resolve --allow-many

Required env: VAULT_DIR. Optional: NAV_DIR (default: $VAULT_DIR/../nav).

Auto-resolve never deletes. It moves redundant copies to
$NAV_DIR/removed-duplicates/, which must be outside VAULT_DIR; move a file back
to undo. A file is moved only when all of these hold:

  1. It matches another file: the same valid PMID, the same valid DOI, or the
     same full title when only one of the two has a PMID.
  2. Nothing contradicts that they are one paper: no two files in the group
     have different PMIDs or DOIs, unlike titles, years more than one apart, or
     author lists with no surname in common.
  3. Its text is also in the copy that is kept: at least 80% of it, with no more
     than about 50 words' worth missing. The second limit protects a copy to
     which the user added notes, which can be a small share of a long paper.

Everything else is reported as UNCERTAIN DUPLICATE and left in place. Rule 3 is
what makes a move safe: a supplement carries the article's DOI, and a page of
reading notes carries its PMID, but their text is not in the article. It also
means an abstract can never replace full text. A missed duplicate is a nuisance;
a moved paper is a loss.

The copy to keep is chosen among those on the highest full-text tier
(fulltext_tier.py): the one that contains the most of the others, then PMID,
integrated, how many of DOI, title, authors and year are filled in, and word
count. File names play no part. It takes over what its header lacks from the
copy that is moved: the PMID, tags, key findings and any property of your own.

If one run would move more than 5 files and more than 5% of the vault, nothing
is moved and the script exits 1: that is what bad metadata looks like. Check the
list with --dry-run, then use --allow-many if it is right.

Symbolic links are ignored: they are not a second copy.

Run it twice in a nightly pipeline: once right after conversion, and again
after PubMed/LLM enrichment. Papers that arrive as PDFs without a PMID get a
noisy Docling-extracted title at first; only after enrichment cleans the title
can a title match against an existing canonical copy succeed.
"""

import json
import os
import re
import shutil
import sys
import unicodedata
from datetime import datetime
from itertools import combinations
from pathlib import Path

from fulltext_tier import fulltext_tier
from note_fields import normalize_title, parse_fields, surnames
from safe_write import write_text

VAULT_DIR = Path(os.environ.get("VAULT_DIR") or sys.exit("ERROR: VAULT_DIR not set in environment")).expanduser()
NAV_DIR = Path(os.environ.get("NAV_DIR") or VAULT_DIR.parent / "nav").expanduser()
REMOVED_DIR = NAV_DIR / "removed-duplicates"
FRONTMATTER_RE = re.compile(r'^---\s*\n(.*?)\n---', re.DOTALL)
# How much of a file's text (as runs of three words) must also be in the kept
# copy. Measured on open-access papers: an abstract is 92-94% inside its own
# PDF, a PDF 56-59% inside the PMC version (which drops references and some
# tables), a supplement 8% inside its article, two papers in one field under 8%.
MIN_CONTAINED = 0.8
MAX_MISSING_RUNS = 50    # real abstracts missed 0 to 21
MIN_COMPARE_WORDS = 20   # less text than this proves nothing
MAX_MOVES, MAX_MOVE_SHARE = 5, 0.05
# These describe one file's text, not the paper, so they are never carried over
ABOUT_THE_FILE = ("full_text", "enrichment_status", "status", "type")


def parse_frontmatter(path: Path) -> dict:
    """parse_fields() for a file, plus its body text as `body`."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}
    return {**parse_fields(m.group(1)), "body": text[m.end():]}


def body_words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text.lower())
    return re.findall(r"\w+", re.sub(r"-\s*\n\s*", "", text))   # rejoin split words


def overlap(part: str, whole: str) -> tuple[float, int]:
    """How much of `part`'s text, as runs of three words, is also in `whole`:
    the share that is, and the number of runs that are not."""
    a, b = body_words(part), body_words(whole)
    if len(a) < MIN_COMPARE_WORDS:
        return 0.0, len(a)
    runs = set(zip(b, b[1:], b[2:]))
    mine = list(zip(a, a[1:], a[2:]))
    missing = sum(r not in runs for r in mine)
    return 1 - missing / len(mine), missing


def is_contained(share: float, missing: int) -> bool:
    return share >= MIN_CONTAINED and missing <= MAX_MISSING_RUNS


def details_conflict(fms: list[dict]) -> str | None:
    """Why the files in a group may be different papers, or None."""
    for field, label in (("doi", "DOIs"), ("pmid", "PMIDs")):
        values = sorted({fm[field] for fm in fms if fm[field]})
        if len(values) > 1:
            return f"different {label}: {', '.join(values)}"
    years = [int(fm["year"]) for fm in fms if (fm["year"] or "").isdecimal()]
    if years and max(years) - min(years) > 1:
        return f"the years differ: {min(years)}, {max(years)}"
    names = [s for s in (surnames(fm["authors"]) for fm in fms) if s]
    if any(not (a & b) for a, b in combinations(names, 2)):
        return "the author lists share no surname"
    titles = [set(normalize_title(fm["title"] or "").split()) for fm in fms]
    if any(a and b and len(a & b) < min(len(a), len(b)) / 2 for a, b in combinations(titles, 2)):
        return "the titles differ"
    return None


def build_registry(exclude: set[Path] | None = None) -> dict:
    """Scan all .md files in vault (excluding _*.md and `exclude`).

    Returns nested dict:
        registry["pmid"][pmid_str]    = [Path, ...]
        registry["doi"][doi_str]      = [Path, ...]
        registry["title"][norm_title] = [(Path, has_pmid_bool), ...]
        registry["papers"]            = number of files scanned
    """
    registry = {"pmid": {}, "doi": {}, "title": {}, "papers": 0}
    exclude = exclude or set()

    for md in sorted(VAULT_DIR.glob("*.md")):
        if md.name.startswith("_") or md in exclude or md.is_symlink():
            continue
        registry["papers"] += 1
        fm = parse_frontmatter(md)

        if fm.get("type") == "grant":
            continue

        pmid = fm.get("pmid")
        doi = fm.get("doi")
        title = fm.get("title") or ""

        if pmid:
            registry["pmid"].setdefault(pmid, []).append(md)
        if doi:
            registry["doi"].setdefault(doi, []).append(md)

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
        if doi in registry["doi"]:
            for existing in registry["doi"][doi]:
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


def pick_keeper(paths: list[Path], fms: dict[Path, dict]) -> tuple[Path, dict[Path, tuple[float, int]]]:
    """Choose the copy to keep from a group of files for one paper.

    Only copies on the group's highest full-text tier can be kept, so JATS is
    never given up for a PDF. Among those, the one that contains the most of the
    others wins. Returns it, with overlap() of each other file's text in it."""
    tiers = {p: fulltext_tier(fms[p]) for p in paths}
    best = None
    for p in paths:
        if tiers[p] < max(tiers.values()):
            continue
        found = {o: overlap(fms[o]["body"], fms[p]["body"]) for o in paths if o != p}
        rank = (sum(is_contained(*v) for v in found.values()), bool(fms[p]["pmid"]),
                bool(fms[p]["integrated"]), sum(bool(fms[p][k]) for k in ("doi", "title", "authors", "year")),
                len(fms[p]["body"].split()))
        if best is None or rank > best[0]:
            best = (rank, p, found)
    return best[1], best[2]


def frontmatter_block(fm_text: str, key: str) -> str | None:
    """The raw line(s) of one field, or None when it is absent or empty. A blank
    line belongs to it when an indented line follows, as in a text after `|`."""
    m = re.search(rf"^{key}:[ \t]*(.*(?:\n(?:[ \t]*\n)*(?:[ \t]+(?=\S)|- ).*)*)", fm_text, re.MULTILINE)
    return m.group(0) if m and m.group(1).strip() not in ("", '""', "''", "[]", "null", "~") else None


def merged_header(keep: Path, source: Path) -> tuple[str, str, list[str]]:
    """What the header of `keep` becomes when `source` is moved out of the vault:
    (header, body, names of what was added). Nothing that `keep` has is changed.
    It gets every field it lacks (the PMID, tags, key findings, `integrated`,
    the user's own properties), the tags it does not have yet, and comments.
    Bytes that are not UTF-8 are left as they are."""
    text = keep.read_text(encoding="utf-8", errors="surrogateescape")
    m = FRONTMATTER_RE.match(text)
    src = FRONTMATTER_RE.match(source.read_text(encoding="utf-8", errors="replace")).group(1)
    fm, added = m.group(1), []
    have, offered = parse_fields(fm), parse_fields(src)

    def put(key: str, block: str) -> None:
        nonlocal fm
        fm = re.sub(rf"^{re.escape(key)}:.*(?:\n(?:[ \t]+|- ).*)*\n?", "", fm, flags=re.MULTILINE).rstrip("\n")
        fm += "\n" + block

    for key in dict.fromkeys(re.findall(r"(?m)^([A-Za-z_][\w -]*):(?:\s|$)", src)):
        if key in ABOUT_THE_FILE:
            continue
        if key in ("pmid", "doi"):   # a placeholder counts as missing
            missing, block = not have[key], offered[key] and f"{key}: {offered[key]}"
        elif key == "tags" and have["tags"]:
            known = {t.lower() for t in have["tags"]}
            new = [t for t in offered["tags"] if t.lower() not in known]
            missing, block = bool(new), "tags: [" + ", ".join(json.dumps(t, ensure_ascii=False) for t in have["tags"] + new) + "]"
        else:
            missing, block = not frontmatter_block(fm, key), frontmatter_block(src, key)
        if missing and block:
            put(key, block)
            added.append(key)
    comments = [c for c in re.findall(r"(?m)^#.*$", src) if c not in fm.split("\n")]
    if comments:
        fm = fm.rstrip("\n") + "\n" + "\n".join(comments)
        added.append("comments")
    # "failed" means PubMed had no match, which is no longer true.
    if "pmid" in added and have["enrichment_status"] in (None, "failed"):
        put("enrichment_status", "enrichment_status: pubmed")
    return fm, text[m.end():], added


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


def plan_moves(registry: dict) -> tuple[list[tuple[Path, Path, str]], int]:
    """Decide what to do with every duplicate group, without changing anything.

    Prints the uncertain ones. Returns the moves as (file, kept copy,
    reason) and the number of uncertain groups."""
    moves, uncertain = [], 0
    moving: set[Path] = set()      # leaves the vault in this run
    undecided: set[Path] = set()   # reported in this run, so it must stay
    kept: set[Path] = set()        # another file is moved because this one stays
    gains_pmid: set[Path] = set()  # wait for the next run to match on the new PMID
    for key_type, key_val, paths in find_all_duplicates(registry):
        # A file can be in two groups (say, one PMID and one DOI match).
        paths = [p for p in paths if p not in moving]
        if len(paths) < 2 or gains_pmid.intersection(paths):
            continue
        match = f"matched by {key_type}={key_val}"
        fms = {p: parse_frontmatter(p) for p in paths}
        reasons, stay = [], []
        conflict = details_conflict(list(fms.values()))
        if conflict:
            reasons, stay = [conflict], paths
        else:
            keep, found = pick_keeper(paths, fms)
            for p, (share, missing) in found.items():
                if len(body_words(fms[p]["body"])) < MIN_COMPARE_WORDS:
                    reasons.append(f"{p.name} has too little text to compare")
                elif share < MIN_CONTAINED:
                    reasons.append(f"only {share:.0%} of the text of {p.name} is in {keep.name}")
                elif not is_contained(share, missing):
                    reasons.append(f"about {missing} words of {p.name} are not in {keep.name}; "
                                   f"they may be your own notes")
                elif p in undecided:
                    reasons.append(f"{p.name} is also in an uncertain group")
                elif p in kept:
                    reasons.append(f"{p.name} is the copy kept for another file in this run")
                else:
                    if fms[p]["pmid"] and not fms[keep]["pmid"]:
                        gains_pmid.add(keep)
                    moves.append((p, keep, f"{share:.0%} of its text is in {keep.name}, {match}"))
                    moving.add(p)
                    kept.add(keep)
                    continue
                stay.append(p)
            if stay:
                stay.insert(0, keep)
        if stay:
            uncertain += 1
            undecided.update(stay)
            print(f"  UNCERTAIN DUPLICATE, left in place: {', '.join(p.name for p in stay)}  "
                  f"({match}; {'; '.join(reasons)})")
    return moves, uncertain


def auto_resolve_duplicates(registry: dict, dry_run: bool = False, allow_many: bool = False) -> int:
    """Move redundant copies to REMOVED_DIR and report the rest. Returns the
    exit code."""
    moves, uncertain = plan_moves(registry)
    if uncertain:
        print(f"{uncertain} uncertain duplicate group(s) need your decision; the files listed were not moved.")
    if not moves:
        if not uncertain:
            print("No duplicates to resolve.")
        return 0

    too_many = len(moves) > MAX_MOVES and len(moves) > MAX_MOVE_SHARE * registry["papers"] and not allow_many
    if dry_run:
        for victim, keep, why in moves:
            print(f"  WOULD MOVE DUPLICATE: {victim.name} -> {REMOVED_DIR}  ({why})")
            added = merged_header(keep, victim)[2]
            if added:
                print(f"  WOULD COPY to {keep.name}: {', '.join(added)}")
    if too_many:
        print(f"ERROR: {len(moves)} of {registry['papers']} papers look like duplicates, which is unusually many. "
              f"Nothing was moved. Check the list with --auto-resolve --dry-run; if it is right, run "
              f"--auto-resolve --allow-many once.")
        return 1
    if dry_run:
        return 0

    moved = failed = 0
    for victim, keep, why in moves:
        try:
            header, body, added = merged_header(keep, victim)
            if added:
                write_text(keep, f"---\n{header}\n---{body}", errors="surrogateescape")
                print(f"  COPIED {', '.join(added)}: {victim.name} -> {keep.name}")
            print(f"  MOVED DUPLICATE: {victim.name} -> {move_out(victim)}  ({why})")
            moved += 1
        except OSError as e:
            failed += 1
            print(f"ERROR: could not resolve {victim.name}: {e}. It was left in place.")
    print(f"Resolved {moved} duplicate(s).")
    return 1 if failed else 0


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
    parser.add_argument("--allow-many", action="store_true",
                        help="With --auto-resolve: move files even if they are an unusually large share of the vault")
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
        return auto_resolve_duplicates(registry, dry_run=args.dry_run, allow_many=args.allow_many)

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
