#!/usr/bin/env python3
"""
added_dates.py: the date-added sidecar for the vault.

Paper frontmatter has no date-added field, and writing one into every note
would change every file's hash and trigger a vault-wide re-embed. So add
dates live in a sidecar in NAV_DIR (not QMD-indexed), keyed by PMID when
known, otherwise by DOI:

    $NAV_DIR/_added-dates.json
    { "<pmid>" | "doi:<doi>": {pmid, doi, file, added, via, basis}, ... }

    via    free-form provenance label: "manual" (default for add-paper.py),
           "digest-save" (an importer that pulls saved papers from a digest),
           or "unknown" (backfilled)
    basis  intake | git-add | birthtime | unknown
           intake    recorded by add-paper.py at creation time
           git-add   earliest commit that added the file, following renames
           birthtime filesystem birth time (unreliable; last resort before unknown)
           unknown   added is null; consumers should exclude it

Consumers: anything that wants "papers added in the last N days", for example
a monthly interest-drift report over recent intake.

Isolation contract: every public helper here catches every exception, logs one
line and returns. Nothing in this module can change an intake script's exit
code, output or the paper bytes. An existing entry is never overwritten, so the
original date and provenance survive upgrades and re-imports. Writers take an
exclusive flock on _added-dates.json.lock, read, merge, write a .tmp and
rename, so two concurrent imports cannot lose an entry. Keep the .lock and
.tmp.* files out of version control.

Sidecar location, first match wins:
  1. $ADDED_DATES_FILE
  2. $NAV_DIR/_added-dates.json
  3. $VAULT_DIR/../nav/_added-dates.json (same default as the other scripts)
If none of these can be resolved, recording is skipped with a log line.

Used by: add-paper.py (record_added after each successful creation),
upgrade-preprints.py (rekey_added when a DOI-only preprint acquires a PMID),
added-dates-backfill.py (repair mode, same lock and merge protocol).
"""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import sys
from pathlib import Path

LOCK_SUFFIX = ".lock"

VIA_DEFAULT = "manual"
BASIS_VALUES = ("intake", "git-add", "birthtime", "unknown")


def default_sidecar() -> Path | None:
    """Resolve the sidecar path from the environment. Never raises."""
    try:
        explicit = os.environ.get("ADDED_DATES_FILE")
        if explicit:
            return Path(explicit).expanduser()
        nav = os.environ.get("NAV_DIR")
        if nav:
            return Path(nav).expanduser() / "_added-dates.json"
        vault = os.environ.get("VAULT_DIR")
        if vault:
            return Path(vault).expanduser().parent / "nav" / "_added-dates.json"
    except Exception:
        pass
    return None


SIDECAR = default_sidecar()


# ── Identity ───────────────────────────────────────────────────────────────────

def normalize_pmid(pmid) -> str | None:
    """Digits only, or None."""
    if pmid is None:
        return None
    s = re.sub(r"\D", "", str(pmid))
    return s or None


def normalize_doi(doi) -> str | None:
    """Lower-case, no https://doi.org/ or doi: prefix; must start with 10."""
    if doi is None:
        return None
    s = str(doi).strip().lower()
    s = re.sub(r"^https?://(dx\.)?doi\.org/", "", s)
    s = re.sub(r"^doi:\s*", "", s).strip()
    return s if s.startswith("10.") else None


def key_for(pmid, doi) -> str | None:
    p = normalize_pmid(pmid)
    if p:
        return p
    d = normalize_doi(doi)
    if d:
        return f"doi:{d}"
    return None


def _clean_label(via) -> str:
    s = re.sub(r"[^a-z0-9_-]", "", str(via or "").strip().lower())
    return s or "unknown"


def make_entry(pmid, doi, file, added, via, basis) -> dict:
    return {
        "pmid": normalize_pmid(pmid),
        "doi": normalize_doi(doi),
        "file": str(file) if file else None,
        "added": added,
        "via": _clean_label(via),
        "basis": basis if basis in BASIS_VALUES else "unknown",
    }


def find_entry(data: dict, pmid=None, doi=None, file=None):
    """Lookup order: PMID key, DOI key, then file name. Returns (key, entry) or (None, None)."""
    p = normalize_pmid(pmid)
    if p and p in data:
        return p, data[p]
    d = normalize_doi(doi)
    if d and f"doi:{d}" in data:
        return f"doi:{d}", data[f"doi:{d}"]
    if file:
        name = Path(str(file)).name
        for k, e in data.items():
            if isinstance(e, dict) and e.get("file") == name:
                return k, e
    return None, None


# ── Storage ────────────────────────────────────────────────────────────────────

def load(path: Path | None = None) -> dict:
    """Read the sidecar. Missing file -> {}. Corrupt JSON raises (callers must not overwrite it)."""
    path = Path(path) if path else SIDECAR
    if path is None or not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("sidecar top level is not an object")
    return data


def _write_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def locked_update(path: Path, mutate, *, create_dirs=True):
    """Exclusive flock on <sidecar>.lock, read, mutate(data) -> bool changed, write tmp + rename.

    Returns mutate's return value. Raises on I/O or JSON errors (callers wrap)."""
    path = Path(path)
    if create_dirs:
        path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + LOCK_SUFFIX)
    with open(lock_path, "a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            data = load(path)
            result = mutate(data)
            if result:
                _write_atomic(path, data)
            return result
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _log(log, msg):
    try:
        if log is not None:
            log(msg)
        else:
            print(msg, file=sys.stderr)
    except Exception:
        pass


# ── Public helpers (never raise) ───────────────────────────────────────────────

def record_added(pmid, doi, file, via=VIA_DEFAULT, *, added=None, basis="intake",
                 path: Path | None = None, log=None) -> str | None:
    """Record a newly created vault file. Returns the key written, or None.

    An existing entry (by PMID, DOI or file) is never overwritten. Never raises."""
    try:
        path = path or SIDECAR
        if path is None:
            _log(log, "  added-dates: no sidecar path (set NAV_DIR or ADDED_DATES_FILE); not recorded")
            return None
        key = key_for(pmid, doi)
        if not key:
            _log(log, f"  added-dates: no PMID or DOI for {file}; not recorded")
            return None
        added = added or datetime.date.today().isoformat()
        entry = make_entry(pmid, doi, file, added, via, basis)
        outcome = {"key": None}

        def mutate(data):
            k, _existing = find_entry(data, pmid, doi, file)
            if k is not None:
                outcome["key"] = None
                return False
            data[key] = entry
            outcome["key"] = key
            return True

        locked_update(path, mutate)
        return outcome["key"]
    except Exception as e:  # isolation contract
        _log(log, f"  added-dates: not recorded for {file} ({e.__class__.__name__}: {e})")
        return None


def rekey_added(old_doi, new_pmid, file=None, *, new_doi=None, path: Path | None = None,
                log=None) -> bool:
    """A DOI-keyed paper acquired a PMID: move its single entry under the PMID,
    keeping added, via and basis. Returns True if an entry was moved. Never raises."""
    try:
        path = path or SIDECAR
        if path is None or not Path(path).exists():
            return False
        p = normalize_pmid(new_pmid)
        if not p:
            return False

        def mutate(data):
            old_key, entry = find_entry(data, None, old_doi, file)
            if old_key is None or old_key == p:
                return False
            if p in data:
                # Two records for one paper: keep the earlier add, drop the other.
                keep = data[p]
                if (entry.get("added") or "9999") < (keep.get("added") or "9999"):
                    keep = entry
                data[p] = keep
            else:
                data[p] = entry
            del data[old_key]
            data[p]["pmid"] = p
            if new_doi and normalize_doi(new_doi):
                data[p]["doi"] = normalize_doi(new_doi)
            if file:
                data[p]["file"] = Path(str(file)).name
            return True

        return bool(locked_update(path, mutate))
    except Exception as e:  # isolation contract
        _log(log, f"  added-dates: re-key failed for {file or old_doi} ({e.__class__.__name__}: {e})")
        return False


def repair_entries(new_entries: dict, rekeys: list, *, path: Path | None = None, log=None) -> dict:
    """Backfill / repair: add entries that are still missing and apply DOI->PMID
    re-keys, under the same lock and merge protocol as creation. new_entries is
    {key: entry}; rekeys is [(old_key, pmid)]. Existing entries are never
    overwritten. Returns counts. Never raises."""
    counts = {"added": 0, "skipped": 0, "rekeyed": 0}
    try:
        path = path or SIDECAR
        if path is None:
            raise ValueError("no sidecar path (set NAV_DIR or ADDED_DATES_FILE)")

        def mutate(data):
            changed = False
            for old_key, pmid in rekeys:
                p = normalize_pmid(pmid)
                if old_key in data and p and p not in data:
                    data[p] = data.pop(old_key)
                    data[p]["pmid"] = p
                    counts["rekeyed"] += 1
                    changed = True
            for key, entry in new_entries.items():
                k, _ = find_entry(data, entry.get("pmid"), entry.get("doi"), entry.get("file"))
                if k is not None or key in data:
                    counts["skipped"] += 1
                    continue
                data[key] = entry
                counts["added"] += 1
                changed = True
            return changed

        locked_update(path, mutate)
    except Exception as e:  # isolation contract
        _log(log, f"  added-dates: repair failed ({e.__class__.__name__}: {e})")
        counts["error"] = str(e)
    return counts
