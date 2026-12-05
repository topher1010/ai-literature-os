#!/usr/bin/env python3
"""
last_checked.py: when each paper was last checked by a nightly upgrader.

upgrade-preprints.py and upgrade-stubs.py check at most --batch N papers a
night. Taking the first N in file-name order meant that in a vault with more
than N candidates the rest were never checked. Instead they take the N least
recently checked: a paper with no record first, then the oldest check.

The check times are derived data, so they live in a sidecar in NAV_DIR, not in
frontmatter (a frontmatter write changes the file hash and triggers a
re-embed):

    $NAV_DIR/_last-checked.json
    { "<scope>": { "<file name>": "<UTC time, YYYY-MM-DDTHH:MM:SSZ>" }, ... }

    scope  the script that checked: "upgrade-preprints" or "upgrade-stubs"

A check is recorded whether or not it found anything. The callers do not
record a check that failed on a network error, so that paper sorts first on
the next run, and do not record anything under --dry-run.

Isolation contract, as in added_dates.py: every public helper catches every
exception, logs one line and returns, so the sidecar can never stop a run. A
missing file reads as empty. A corrupt file also reads as empty (one log
line); the next record replaces it and keeps the bad copy as
_last-checked.json.corrupt. The data is disposable: losing it only means every
paper sorts first once. Writers take an exclusive flock on
_last-checked.json.lock, read, merge, write a .tmp and rename. Keep the .lock,
.tmp.* and .corrupt files out of version control.

Sidecar location: $NAV_DIR/_last-checked.json, else
$VAULT_DIR/../nav/_last-checked.json (the default the other scripts use).
"""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import sys
from pathlib import Path

FILENAME = "_last-checked.json"
LOCK_SUFFIX = ".lock"


def default_sidecar() -> Path | None:
    """Resolve the sidecar path from the environment. Never raises."""
    try:
        nav = os.environ.get("NAV_DIR")
        if nav:
            return Path(nav).expanduser() / FILENAME
        vault = os.environ.get("VAULT_DIR")
        if vault:
            return Path(vault).expanduser().parent / "nav" / FILENAME
    except Exception:
        pass
    return None


def _log(log, msg):
    try:
        if log is not None:
            log(msg)
        else:
            print(msg, file=sys.stderr)
    except Exception:
        pass


def _read(path: Path) -> dict:
    """Missing or empty -> {}. Corrupt raises ValueError."""
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError("unexpected shape")
    return data


def load_times(scope, *, path: Path | None = None, log=None) -> dict:
    """{file name: time} for one scope. Missing or corrupt -> {} with one log line.
    Never raises."""
    try:
        path = Path(path) if path else default_sidecar()
        if path is None:
            _log(log, "  last-checked: no sidecar path (set NAV_DIR); using file-name order")
            return {}
        if not path.exists():
            _log(log, f"  last-checked: no {path.name} yet; every paper counts as never checked")
            return {}
        times = _read(path).get(scope, {})
        return {str(k): str(v) for k, v in times.items()}
    except Exception as e:
        _log(log, f"  last-checked: {e.__class__.__name__} reading the sidecar; treating it as empty "
                  f"(the next record replaces it and keeps the bad copy as {FILENAME}.corrupt)")
        return {}


def order_least_recent(files, times) -> list:
    """Never-checked first, then oldest check; file name breaks ties."""
    return sorted(files, key=lambda f: (times.get(Path(f).name, ""), Path(f).name))


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def record_checked(scope, name, *, when: str | None = None, path: Path | None = None,
                   log=None) -> bool:
    """Record that file `name` was checked now (or at `when`). Returns True on
    success. Never raises."""
    try:
        path = Path(path) if path else default_sidecar()
        if path is None:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(path.name + LOCK_SUFFIX)
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    data = _read(path)
                except ValueError:
                    # Already reported once by load_times; replace it quietly.
                    os.replace(path, path.with_name(path.name + ".corrupt"))
                    data = {}
                data.setdefault(scope, {})[Path(str(name)).name] = when or _now()
                _write_atomic(path, data)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        return True
    except Exception as e:  # isolation contract
        _log(log, f"  last-checked: not recorded for {name} ({e.__class__.__name__}: {e})")
        return False
