#!/usr/bin/env python3
"""
refetch-fulltext.py: get the full text of papers in the vault again.

Run it once if your vault was built before December 30, 2026. Until then the
converter left out introductions that have no section title, figure legends and
tables, and retractions were not recorded. This command fetches each paper that
came from PubMed Central again, converts it, and replaces the text of the note.

    refetch-fulltext.py --dry-run           # list what would change; writes no note
    refetch-fulltext.py --limit 100         # update up to 100 papers, then stop
    refetch-fulltext.py                     # the rest
    refetch-fulltext.py --notices           # only look for retractions, concerns,
                                            # corrections and wrong paper types
    refetch-fulltext.py --again FILE.md     # do a paper again that is already done
    refetch-fulltext.py --unedited FILE.md  # say that this note holds nothing of
                                            # yours (without FILE: that no note does)

It covers papers whose text came from PMC (enrichment_status pmcid or epmc) and
abstract-only papers with a PMC number. Papers from PDFs, publisher pages and
bioRxiv are not touched, except by --notices.

What it does to a note:
  - The old file is saved to $NAV_DIR/replaced-notes/ first.
  - Only the text changes, and in the header the fields PubMed supplies: type
    (unless you set one), publication_types, retracted, notices. Tags, key
    findings and your own properties stay exactly as they are.
  - A note is left alone, and listed as KEPT, if it holds anything that PMC and
    PubMed do not account for: a sentence, one word, a [[link]], a callout, a task,
    a highlight. The same goes if the new text would lack something. If a KEPT
    note holds nothing of yours, say so with --unedited and run it again.
  - A note that is changed while the command runs is left alone and reported as
    an ERROR; the next run does it.
  - What it cannot see: text you deleted comes back, and a remark that is word for
    word a line of the paper counts as the paper's.

Notes that are as the pipeline wrote them are listed by checksum in
$NAV_DIR/_pipeline-texts.txt. For notes from before that list existed, both this
command and --notices compare the text with PMC or PubMed and add the ones that
nobody has edited; later upgrades replace only the text of listed notes, or text
they can account for in the same way.

Stopping and going on: every finished paper is recorded in $NAV_DIR/_refetch.json,
so you can stop with Ctrl-C and run the same command again. What a dry run
downloads is kept in $NAV_DIR/refetch-cache/ until it is used.

It asks NCBI for one paper at a time, at most two per second (NCBI allows
three), and stops after five failures in a row. For more than about 100 papers
NCBI asks that you run it at night (US Eastern time) or at the weekend. Do not
run it while the nightly sync is running. Changed notes are embedded again by
the next sync, which is billed.

Required env: VAULT_DIR. Optional: NAV_DIR (default $VAULT_DIR/../nav),
NCBI_API_KEY. Needs PyYAML. Exit code: 1 if a paper could not be fetched or read.
"""

import argparse
import datetime
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from frontmatter_yaml import append_field, field_values, load_note, replace_fields
from jats_text import article_root, is_full_text, jats_to_markdown
from pubmed_record import parse_article, status_fields
from safe_write import NoteNotWritten, is_unedited, remember, replace_body, write_text
from text_compare import keeps_content, unaccounted

VAULT_DIR = Path(os.environ.get("VAULT_DIR") or sys.exit("ERROR: VAULT_DIR not set in environment")).expanduser()
NAV_DIR = Path(os.environ.get("NAV_DIR") or VAULT_DIR.parent / "nav").expanduser()
STATE = NAV_DIR / "_refetch.json"
CACHE = NAV_DIR / "refetch-cache"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
VERSION = 1            # of the converter; raise it to have every paper done again
DELAY = 0.5            # seconds between requests
WAITS = (5, 30)        # before the 2nd and 3rd attempt
MAX_FAILURES = 5
CACHE_DAYS = 30


class NoAnswer(Exception):
    """The server could not be reached, or sent something else than was asked for
    (an error page, an empty reply), as opposed to "there is nothing"."""


class OnlyBackupSilent(Exception):
    """PMC said that it has no full text, and Europe PMC, the backup, is down."""


MAX_BACKUP_FAILURES = 3
_backup_failures = 0   # in a row; then Europe PMC is not asked again in this run


def get(url, params=None, waits=WAITS):
    """The answer as text, or None for a 404."""
    if params:
        key = os.environ.get("NCBI_API_KEY")
        url += "?" + urlencode({**params, **({"api_key": key} if key else {})})
    for wait in (*waits, None):
        time.sleep(DELAY)
        try:
            with urlopen(Request(url, headers={"User-Agent": "ai-literature-os/1.0"}), timeout=90) as r:
                return r.read().decode("utf-8", errors="replace")
        except (OSError, HTTPException) as e:
            if isinstance(e, HTTPError) and e.code == 404:
                return None
            if wait is None:
                raise NoAnswer(f"{type(e).__name__}: {e}") from e
            print(f"    no answer ({e}); trying again in {wait} s")
            time.sleep(wait)


def new_text(pmcid):
    """The paper's full text as Markdown, or None if both servers say that they
    have none. Raises NoAnswer if PMC said nothing usable (and Europe PMC does
    not have the text), and OnlyBackupSilent if PMC has none and Europe PMC does
    not answer."""
    global _backup_failures
    cached = CACHE / f"{pmcid}.xml"
    if cached.exists() and time.time() - cached.stat().st_mtime < CACHE_DAYS * 86400:
        try:
            text = jats_to_markdown(article_root(cached.read_text(encoding="utf-8")))
        except ValueError:
            text = None
        if is_full_text(text):   # anything else is not used, whoever put it there
            return text

    def ask(url, params=None, waits=WAITS):
        """The full text from one server, or None if it has none."""
        xml = get(url, params, waits)
        text = jats_to_markdown(article_root(xml)) if xml is not None else None
        if not is_full_text(text):
            return None
        CACHE.mkdir(parents=True, exist_ok=True)
        write_text(cached, xml)
        return text

    pmc_problem = None
    try:
        text = ask(EUTILS, {"db": "pmc", "id": pmcid[3:], "retmode": "xml"})
        if text:
            return text
    except (NoAnswer, ValueError) as e:
        pmc_problem = f"PMC: {e}"

    if _backup_failures >= MAX_BACKUP_FAILURES:
        backup_problem = "Europe PMC: not asked, it is down"
    else:
        try:   # once is enough when PMC has answered
            text = ask(f"{EPMC}/{pmcid}/fullTextXML", waits=WAITS if pmc_problem else ())
            _backup_failures, backup_problem = 0, None
            if text:
                return text
        except (NoAnswer, ValueError) as e:
            _backup_failures += 1
            backup_problem = f"Europe PMC: {e}"
    if pmc_problem:
        raise NoAnswer("; ".join(filter(None, (pmc_problem, backup_problem))))
    if backup_problem:
        raise OnlyBackupSilent(backup_problem)
    return None


def pubmed_records(pmids):
    """{pmid: parse_article()} for many papers, 200 per request."""
    records = {}
    for i in range(0, len(pmids), 200):
        xml = get(EUTILS, {"db": "pubmed", "id": ",".join(pmids[i:i + 200]), "retmode": "xml"})
        try:
            root = ET.fromstring(xml or "")
        except ET.ParseError as e:
            raise NoAnswer(f"PubMed's answer is not XML: {' '.join((xml or '').split())[:60]!r}") from e
        if root.tag != "PubmedArticleSet":
            raise NoAnswer(f"PubMed's answer is not a list of papers but <{root.tag}>")
        for article in root.iter("PubmedArticle"):
            record = parse_article(article)
            records[record["pmid"]] = record
    return records


def updated_header(header, record, **extra):
    """The header with what PubMed says about the paper, and nothing else changed."""
    now, new = field_values(header), dict(extra)
    status = status_fields(record) if record else {}
    if (now.get("type") or "primary") not in ("primary", "research"):
        status.pop("type", None)   # the user's own
    for key, value in status.items():
        if value is not None:
            new[key] = value
    blocks = {}
    for key, value in new.items():
        lines = []
        append_field(lines, key, value)
        blocks[key] = "\n".join(lines)
    return replace_fields(header, blocks) if blocks else header


def notices_changed(header, record):
    """Whether there is news about a paper that is worth rewriting its note for.
    Every rewritten note is embedded again, so a missing list of publication
    types alone is not."""
    now, status = field_values(header), status_fields(record)
    return (status["notices"] or []) != (now.get("notices") or []) \
        or bool(status["retracted"]) != (now.get("retracted") == "true") \
        or (now.get("type") or "primary") in ("primary", "research") and status["type"] != "primary"


def check_unchanged(path, header, body):
    """The vault is read at the start of the run, which can take hours. A note
    that was changed since then is left alone, not overwritten with what it was."""
    try:
        same = load_note(path) == (header, body)
    except (OSError, ValueError):
        same = False
    if not same:
        raise NoteNotWritten(f"{path.name} was changed while this command was running; run it again for this note")


def describe(old, new):
    """What the new text adds, in a few words."""
    def tables(t):
        return len(re.findall(r"(?m)^\|(?: ?-+ ?\|)+$", t))

    def legends(t):
        return len(re.findall(r"(?m)^\*\*(?:Fig|Video|Extended Data Fig|Scheme)", t))

    more = [f"{n(new) - n(old):+d} {what}" for n, what in ((tables, "tables"), (legends, "legends")) if n(new) != n(old)]
    if "## Main text" in new and "## Main text" not in old:
        more.append("introduction or other text without a section title")
    return f"{len(old.split()):,} -> {len(new.split()):,} words" + (f" ({', '.join(more)})" if more else "")


def read_vault(files):
    """[(path, header, body, fields)], and how many notes could not be read."""
    notes, unreadable = [], 0
    for path in files or sorted(p for p in VAULT_DIR.glob("*.md") if not p.name.startswith("_")):
        path = path if path.exists() else VAULT_DIR / path
        try:
            header, body = load_note(path)
        except (OSError, ValueError) as e:
            print(f"ERROR: {path.name} left alone: {e}")
            unreadable += 1
            continue
        notes.append((path, header, body, field_values(header)))
    return notes, unreadable


def update_notices(notes, dry_run):
    """--notices. Returns the number of notes that could not be written."""
    records = pubmed_records(sorted({f["pmid"] for *_, f in notes if str(f.get("pmid") or "").isdigit()}))
    changed = failed = 0
    for path, header, body, fields in notes:
        record = records.get(fields.get("pmid"))
        if record and not dry_run and fields.get("enrichment_status") == "abstract-only" \
                and not is_unedited(body) and not unaccounted(body, record["abstract"]):
            remember(body, path.name)   # so that its PDF, or PMC, may replace it later
        if not record or not notices_changed(header, record):
            continue
        if not dry_run:
            try:
                check_unchanged(path, header, body)
            except NoteNotWritten as e:
                print(f"ERROR: left alone: {e}")
                failed += 1
                continue
        changed += 1
        flag = "RETRACTED" if record["retracted"] else "; ".join(record["notices"]) or f"type: {record['type']}"
        print(f"{'WOULD FLAG' if dry_run else 'FLAGGED'} {path.name}: {flag}")
        if not dry_run:
            try:
                write_text(path, f"---\n{updated_header(header, record)}\n---{body}")
            except (NoteNotWritten, ValueError) as e:
                print(f"ERROR: {path.name} left alone: {e}")
                failed += 1
    print(f"\nChecked {len(records)} papers with a PMID; {changed} {'would change' if dry_run else 'changed'}.")
    return failed


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", type=Path, help="notes to do (default: the whole vault)")
    parser.add_argument("--dry-run", action="store_true", help="list what would change; write no note")
    parser.add_argument("--limit", type=int, default=0, help="stop after N papers (0 = no limit)")
    parser.add_argument("--notices", action="store_true", help="only update retractions, corrections and paper types")
    parser.add_argument("--again", action="store_true", help="include papers that are already done")
    parser.add_argument("--unedited", action="store_true",
                        help="record that the notes hold no words of yours, so their text may be replaced; changes no note")
    args = parser.parse_args()

    notes, failed = read_vault(args.files)
    if args.unedited:
        new = [(path, body) for path, _, body, _ in notes if not is_unedited(body)]
        for path, body in new if not args.dry_run else ():
            remember(body, path.name)
        print(f"{len(new)} note(s) {'would be' if args.dry_run else 'are now'} listed as holding nothing of yours; "
              f"{len(notes) - len(new)} already were.")
        return 1 if failed else 0
    if args.notices:
        try:
            return 1 if update_notices(notes, args.dry_run) + failed else 0
        except NoAnswer as e:
            print(f"ERROR: PubMed did not answer ({e}). Nothing more was changed; run the command again.")
            return 1

    try:
        state = json.loads(STATE.read_text()) if STATE.exists() else {}
    except ValueError as e:
        print(f"ERROR: {STATE} cannot be read ({e}). Nothing was changed. Delete it to go through all papers again.")
        return 1
    todo = [n for n in notes if n[3].get("enrichment_status") in ("pmcid", "epmc")
            or n[3].get("enrichment_status") == "abstract-only" and n[3].get("pmcid")]
    done = 0 if args.again else sum(state.get(n[0].name, {}).get("version") == VERSION for n in todo)
    if not args.again:
        todo = [n for n in todo if state.get(n[0].name, {}).get("version") != VERSION]
    print(f"{len(todo)} papers from PMC to do, {done} already done.")
    if args.limit:
        todo = todo[:args.limit]

    counts, in_a_row, records = {}, 0, {}
    try:
        for i, (path, header, body, fields) in enumerate(todo):
            if i % 200 == 0:
                records = pubmed_records([n[3]["pmid"] for n in todo[i:i + 200] if str(n[3].get("pmid") or "").isdigit()])
            record = records.get(fields.get("pmid"))
            pmcid = str(fields.get("pmcid") or (record or {}).get("pmcid") or "")
            print(f"[{i + 1}/{len(todo)}] {path.name}")
            try:
                result = one_paper(path, header, body, fields, record, pmcid, args.dry_run)
                in_a_row = 0
            except NoAnswer as e:
                print(f"    ERROR: {pmcid} could not be fetched ({e})")
                result, in_a_row = "failed", in_a_row + 1
            except (NoteNotWritten, ValueError) as e:
                print(f"    ERROR: left alone: {e}")
                result = "failed"
            counts[result] = counts.get(result, 0) + 1
            if result != "failed" and not args.dry_run:
                state[path.name] = {"version": VERSION, "result": result,
                                    "when": datetime.datetime.now().isoformat(timespec="seconds")}
                write_text(STATE, json.dumps(state, indent=1, sort_keys=True))
                (CACHE / f"{pmcid}.xml").unlink(missing_ok=True)
            if in_a_row == MAX_FAILURES:
                print(f"Stopped after {MAX_FAILURES} failures in a row. Run the same command later to go on.")
                break
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to go on.")
    except NoAnswer as e:
        print(f"ERROR: PubMed did not answer ({e}). Run the same command later to go on.")
        counts["failed"] = counts.get("failed", 0) + 1
    print("\n" + (", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "Nothing to do") + ".")
    return 1 if failed + counts.get("failed", 0) else 0


def one_paper(path, header, body, fields, record, pmcid, dry_run):
    """Returns what happened, in a word or two."""
    if not re.fullmatch(r"PMC\d+", pmcid):
        print("    no PMC number; left as it is")
        return "no PMC number"
    try:
        new = new_text(pmcid)
    except OnlyBackupSilent as e:
        print(f"    PMC has no full text for it now; left as it is ({e})")
        return "no full text at PMC, Europe PMC silent"
    if not new:
        print("    PMC has no full text for it now; left as it is")
        return "no full text"
    if not keeps_content(body, new, path.name, lambda line: print("  " + line), more=lambda: (record or {}).get("abstract")):
        return "kept"
    extra = {} if fields.get("enrichment_status") != "abstract-only" else \
        {"full_text": True, "enrichment_status": "pmcid", "pmcid": pmcid}
    new_header = updated_header(header, record, **extra)
    if " ".join(new.split()) == " ".join(body.split()) and new_header == header:
        print("    unchanged")
        if not dry_run and not is_unedited(body):
            remember(body, path.name)
        return "unchanged"
    if not dry_run:
        check_unchanged(path, header, body)
    print(f"    {'would become' if dry_run else 'updated'}: {describe(body, new)}"
          + (" RETRACTED" if record and record["retracted"] else ""))
    if not dry_run:
        replace_body(path, f"---\n{new_header}\n---\n\n{new}\n", lambda line: print("  " + line))
    return "would change" if dry_run else "updated"


if __name__ == "__main__":
    sys.exit(main())
