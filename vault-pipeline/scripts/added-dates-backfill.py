#!/usr/bin/env python3
"""
added-dates-backfill.py: backfill and repair mode for the date-added sidecar
($NAV_DIR/_added-dates.json, see added_dates.py).

Run once after adopting the sidecar on an existing vault, then any time you
want to fill gaps (for example before a report that groups papers by add date).

For every vault file without a sidecar entry (looked up by PMID, then DOI, then
file name):
  1. earliest commit in the git repo that tracks the vault that added the file,
     following renames (git log --follow --diff-filter=A), basis "git-add".
     This also dates papers whose first version carried neither PMID nor DOI;
  2. else the filesystem birth time when the filesystem reports one, basis
     "birthtime";
  3. else added: null, basis "unknown" (consumers should exclude it).
via is "unknown" for every backfilled entry: commit dates say nothing about
how a paper arrived. If the vault is not in a git repo, step 1 is skipped.

Repair also re-keys a DOI-keyed entry under the PMID when the file now carries
one (DOI-only preprint later published), keeping added, via and basis.

Existing entries are never overwritten. Writes go through
added_dates.repair_entries (same flock + tmp/rename as creation). --dry-run
writes nothing.

Required env: VAULT_DIR (or --vault). Sidecar path: see added_dates.py.

Usage:
    python3 added-dates-backfill.py --dry-run          # counts only
    python3 added-dates-backfill.py                    # backfill / repair
    python3 added-dates-backfill.py --json             # machine-readable summary
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import added_dates  # noqa: E402


def read_identity(path: Path):
    """pmid, doi from a vault note's frontmatter (regex, like add-paper.load_vault_index)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    fm = m.group(1) if m else text[:4000]
    pm = re.search(r"^pmid:\s*['\"]?([0-9]+)", fm, re.MULTILINE)
    dm = re.search(r"^doi:\s*(.+)$", fm, re.MULTILINE)
    pmid = pm.group(1) if pm else None
    doi = dm.group(1).strip().strip("'\"") if dm else None
    return pmid, added_dates.normalize_doi(doi)


def git_toplevel(path: Path) -> Path | None:
    """The git repo that contains `path`, or None."""
    try:
        out = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    top = out.stdout.strip()
    return Path(top) if out.returncode == 0 and top else None


def git_first_added(repo: Path | None, path: Path) -> str | None:
    """Earliest commit date (YYYY-MM-DD) that added this file, following renames."""
    if repo is None:
        return None
    try:
        rel = path.resolve().relative_to(repo.resolve())
    except ValueError:
        return None
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "log", "--follow", "--diff-filter=A",
             "--format=%ad", "--date=short", "--", str(rel)],
            capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = [l.strip() for l in out.stdout.splitlines() if l.strip()]
    return lines[-1] if lines else None


def birthtime(path: Path) -> str | None:
    """Filesystem birth time as YYYY-MM-DD, or None when the filesystem does not report one."""
    try:
        st = os.stat(path)
        ts = getattr(st, "st_birthtime", None)
        if ts is None:
            out = subprocess.run(["stat", "-c", "%W", str(path)], capture_output=True,
                                 text=True, timeout=10, check=False)
            ts = float(out.stdout.strip() or 0)
        if not ts or ts <= 0:
            return None
        return datetime.datetime.fromtimestamp(ts).date().isoformat()
    except Exception:
        return None


def plan(vault: Path, data: dict, repo: Path | None, *, limit: int = 0, verbose=lambda m: None):
    """Decide what the sidecar is missing. Returns (new_entries, rekeys, counts)."""
    new_entries, rekeys = {}, []
    counts = {"files": 0, "present": 0, "rekey": 0, "git-add": 0, "birthtime": 0,
              "unknown": 0, "no-identity": 0}
    files = sorted(p for p in vault.glob("*.md") if not p.name.startswith("_"))
    for path in files:
        counts["files"] += 1
        pmid, doi = read_identity(path)
        key = added_dates.key_for(pmid, doi)
        if not key:
            counts["no-identity"] += 1
            verbose(f"no PMID or DOI: {path.name}")
            continue
        k, entry = added_dates.find_entry(data, pmid, doi, path.name)
        if k is not None:
            if pmid and k.startswith("doi:") and added_dates.normalize_pmid(pmid) not in data:
                rekeys.append((k, pmid))
                counts["rekey"] += 1
                verbose(f"re-key {k} -> {pmid}: {path.name}")
            else:
                counts["present"] += 1
            continue
        if limit and (len(new_entries) >= limit):
            continue
        added = git_first_added(repo, path)
        basis = "git-add"
        if not added:
            added = birthtime(path)
            basis = "birthtime" if added else "unknown"
        counts[basis] += 1
        new_entries[key] = added_dates.make_entry(pmid, doi, path.name, added, "unknown", basis)
        verbose(f"{basis} {added}: {path.name}")
    return new_entries, rekeys, counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    env_vault = os.environ.get("VAULT_DIR")
    ap.add_argument("--vault", type=Path, default=Path(env_vault).expanduser() if env_vault else None)
    ap.add_argument("--sidecar", type=Path, default=added_dates.SIDECAR)
    ap.add_argument("--repo", type=Path, default=None,
                    help="git repo that tracks the vault (default: auto-detect from --vault)")
    ap.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    ap.add_argument("--limit", type=int, default=0, help="stop after N new entries (testing)")
    ap.add_argument("--json", action="store_true", help="print a JSON summary")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    if args.vault is None:
        print("ERROR: VAULT_DIR not set and --vault not given", file=sys.stderr)
        return 2
    if args.sidecar is None:
        print("ERROR: no sidecar path (set NAV_DIR or ADDED_DATES_FILE, or pass --sidecar)",
              file=sys.stderr)
        return 2

    try:
        data = added_dates.load(args.sidecar)
    except Exception as e:
        print(f"sidecar unreadable, refusing to touch it: {e}", file=sys.stderr)
        return 2

    repo = args.repo or git_toplevel(args.vault)
    verbose = (lambda m: print(m, file=sys.stderr)) if args.verbose else (lambda m: None)
    new_entries, rekeys, counts = plan(args.vault, data, repo, limit=args.limit, verbose=verbose)
    summary = {"sidecar": str(args.sidecar), "repo": str(repo) if repo else None,
               "existing": len(data), "planned": counts, "dry_run": args.dry_run}

    if args.dry_run:
        summary["written"] = None
    else:
        summary["written"] = added_dates.repair_entries(new_entries, rekeys, path=args.sidecar)

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        c = counts
        print(f"Vault files {c['files']}; entries present {c['present']}; re-keyed DOI->PMID {c['rekey']}; "
              f"new: git-add {c['git-add']}, birthtime {c['birthtime']}, unknown {c['unknown']}; "
              f"no identity {c['no-identity']}.")
        if args.dry_run:
            print("[DRY RUN] nothing written")
        else:
            print(f"Written: {summary['written']}")
    return 0 if "error" not in (summary.get("written") or {}) else 1


if __name__ == "__main__":
    sys.exit(main())
