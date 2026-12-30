#!/usr/bin/env python3
"""
paperqa-index.py - Build and maintain a PaperQA2 index from the vault.

Builds the index by adding each paper manually with citation info from YAML
frontmatter - this skips PaperQA2's LLM citation-extraction step entirely.
Only the embedding API (OpenRouter/Gemini) is called during indexing.

Incremental mode (default): loads the existing index and only embeds papers
not already present, or whose body text has changed since the last index run.
The old text of a changed paper, and the text of a paper that is no longer in
the vault, are removed from the index, so an answer cannot cite them.

State lives in a sidecar JSON file, indexed-files.json:
    {file name: {"body": sha256 of the body text, "dockey": PaperQA2 key}}
The key is the md5 of the whole file when it was indexed, which is also
PaperQA2's own default. Sidecars written before the key was recorded hold only
the body hash. Keys are filled in where the file has not changed since; for the
rest the index cannot tell stale text from current text, and the run reports an
ERROR if there is any. One --rebuild fixes that for good.

Body-only hashing avoids re-indexing on pure frontmatter edits (integration
tags, etc.); a real body change from upgrade-stubs.py / upgrade-preprints.py
shifts the hash and forces re-index.

Pass --rebuild to force a full re-index from scratch. It embeds every paper
again, which is billed. The current index stays in use until the new one has
every paper that the current one has. If the rebuild falls short of that, because
the credit ran out for example, what it did is saved as docs.pkl.partial and
indexed-files.json.partial, and the next --rebuild goes on from there. Runs
without --rebuild do not touch it. Delete the two files to start over.

If the vault looks empty, or more than half of an index of 100 or more papers
would be removed, nothing is changed: an unmounted or wrong VAULT_DIR looks
exactly like that. Use --rebuild if the papers really are gone.

If the index exists but cannot be read, or one of its two files is missing,
nothing is changed either: embedding every paper again is billed, so only
--rebuild does it.

Exit code: 0 when the index matches the vault, 1 when a paper could not be
indexed (the others are still saved, and it is retried next run), when stale
text could not be removed, when the index cannot be read, or when the run
refused to remove papers.

Required env: VAULT_DIR, OPENROUTER_API_KEY.
Optional env:
    OPENROUTER_API_KEY_PAPERQA: separate billing key for PaperQA2 calls;
                                 overrides OPENROUTER_API_KEY when set.
    PQA_INDEX_DIR:             path to index dir (default: $NAV_DIR/paperqa-index).
    NAV_DIR:                   used to derive PQA_INDEX_DIR if unset.
    PQA_LLM:                   answer-synthesis model
                                 (default: openrouter/anthropic/claude-sonnet-5.5).
    PQA_SUMMARY_LLM:           evidence-summary model
                                 (default: openrouter/anthropic/claude-haiku-4.5).
    PQA_EMBEDDING_MODEL:       embedding model
                                 (default: openrouter/google/gemini-embedding-2-preview).

All model calls go through OpenRouter; no Anthropic-direct API key is needed
(PaperQA2 invokes Sonnet/Haiku for synthesis through the OpenRouter route).
"""

import asyncio
import hashlib
import json
import os
import sys
import pickle  # noqa: S403 - PaperQA2's index format requires this
from pathlib import Path

from safe_write import replacing, write_text


def _env_path(name: str, required: bool = True, default: Path | None = None) -> Path | None:
    v = os.environ.get(name)
    if v:
        return Path(v).expanduser()
    if default is not None:
        return default
    if required:
        sys.exit(f"ERROR: {name} not set in environment")
    return None


VAULT_DIR = _env_path("VAULT_DIR")
assert VAULT_DIR is not None
NAV_DIR = _env_path("NAV_DIR", default=VAULT_DIR.parent / "nav")
INDEX_DIR = _env_path("PQA_INDEX_DIR", default=NAV_DIR / "paperqa-index")

# Prefer the PaperQA-dedicated OpenRouter key (separate billing line) when set,
# otherwise fall back to the shared OPENROUTER_API_KEY.
if os.environ.get("OPENROUTER_API_KEY_PAPERQA"):
    os.environ["OPENROUTER_API_KEY"] = os.environ["OPENROUTER_API_KEY_PAPERQA"]

if not os.environ.get("OPENROUTER_API_KEY"):
    sys.exit("ERROR: OPENROUTER_API_KEY not set in environment")

INDEX_FILE = INDEX_DIR / "docs.pkl"
INDEXED_FILES = INDEX_DIR / "indexed-files.json"
PARTIAL_INDEX = INDEX_DIR / "docs.pkl.partial"
PARTIAL_FILES = INDEX_DIR / "indexed-files.json.partial"

from paperqa import Docs, Settings  # noqa: E402
from paperqa.settings import ParsingSettings, MultimodalOptions  # noqa: E402


SETTINGS = Settings(
    llm=os.environ.get("PQA_LLM", "openrouter/anthropic/claude-sonnet-5.5"),
    summary_llm=os.environ.get(
        "PQA_SUMMARY_LLM", "openrouter/anthropic/claude-haiku-4.5"
    ),
    embedding=os.environ.get(
        "PQA_EMBEDDING_MODEL", "openrouter/google/gemini-embedding-2-preview"
    ),
    verbosity=0,
    parsing=ParsingSettings(
        use_doc_details=False,
        multimodal=MultimodalOptions.OFF,
    ),
)


def parse_yaml_frontmatter(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    yaml_block = text[3:end]
    result = {}
    for line in yaml_block.splitlines():
        if ":" in line and not line.strip().startswith("-"):
            key, _, val = line.partition(":")
            result[key.strip()] = val.strip().strip('"').strip("'")
    return result


def body_hash(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            text = text[end + 4:]
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def file_key(path: Path) -> str:
    """PaperQA2's default document key: md5 of the file's bytes."""
    return hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()


def load_index_sidecar(path: Path = INDEXED_FILES) -> dict[str, dict]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text())
    if isinstance(raw, dict):
        # Older sidecars map the name straight to the body hash.
        return {name: v if isinstance(v, dict) else {"body": v, "dockey": None}
                for name, v in raw.items()}
    if isinstance(raw, list):
        print(f"  Migrating legacy flat-list sidecar ({len(raw)} entries) to hash map...")
        migrated: dict[str, dict] = {}
        for fname in raw:
            p = VAULT_DIR / fname
            if p.exists():
                migrated[fname] = {"body": body_hash(p), "dockey": None}
        return migrated
    raise ValueError(f"{path.name} does not hold a list of papers")


def remove_stale(docs, indexed: dict[str, dict], superseded: set[str]) -> tuple[int, int]:
    """Drop documents that no longer belong to a paper in the vault.

    `superseded` holds the keys of papers that were deleted or re-indexed in
    this run. Returns (documents removed, documents known to be stale that
    could not be identified)."""
    in_use = {e["dockey"] for e in indexed.values() if e["dockey"]}
    unowned = set(docs.docs) - in_use
    unknown = sum(1 for e in indexed.values() if not e["dockey"])
    # With every paper's key known, whatever is left over is stale. Otherwise
    # some of it belongs to papers whose key was never recorded.
    stale = unowned if unknown == 0 else unowned & superseded
    for key in stale:
        # By docname, not dockey: only that path also frees the citation name.
        docs.delete(docname=docs.docs[key].docname)
    return len(stale), max(0, len(unowned - stale) - unknown)


def make_citation(meta: dict, filename: str) -> str:
    authors = meta.get("authors", meta.get("first_author", ""))
    year = meta.get("year", "")
    title = meta.get("title", filename)
    journal = meta.get("journal", "")
    doi = meta.get("doi", "")

    title = title.strip('"').strip("'")

    parts = []
    if authors:
        parts.append(authors)
    if title:
        parts.append(f'"{title}"')
    if journal:
        parts.append(journal)
    if year:
        parts.append(str(year))
    if doi:
        parts.append(f"doi:{doi}")

    return ", ".join(parts) if parts else f"Unknown, {filename}"


async def build_index() -> int:
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    rebuild = "--rebuild" in sys.argv

    papers = sorted(
        [p for p in VAULT_DIR.glob("*.md") if not p.name.startswith("_")]
    )
    print(f"Vault: {len(papers)} papers")
    print(f"Index: {INDEX_FILE}")

    docs = Docs()
    indexed: dict[str, dict] = {}

    # Embedding every paper again is billed, so it is never done unasked because
    # a file is damaged or missing.
    if not rebuild and INDEX_FILE.exists() != INDEXED_FILES.exists():
        lost = INDEX_FILE if INDEXED_FILES.exists() else INDEXED_FILES
        print(f"ERROR: {lost} is missing, and the index cannot be used without it. Nothing was changed. "
              f"Put the file back, or run --rebuild (embeds every paper again, billed).")
        return 1

    going_on = rebuild and PARTIAL_INDEX.exists() and PARTIAL_FILES.exists()
    source, sidecar = (PARTIAL_INDEX, PARTIAL_FILES) if going_on else (INDEX_FILE, INDEXED_FILES)
    if going_on or not rebuild and INDEX_FILE.exists() and INDEXED_FILES.exists():
        print("Going on with the rebuild that was not finished..." if going_on else "Loading existing index...")
        try:
            with open(source, "rb") as f:
                docs = pickle.load(f)  # noqa: S301
            indexed = load_index_sidecar(sidecar)
            print(f"  Loaded: {len(indexed)} papers already indexed")
        except Exception as e:
            what = f"Move the two .partial files out of {INDEX_DIR} and run --rebuild again to start over" if going_on \
                else "Put back a copy that works, or run --rebuild"
            print(f"ERROR: {source.name} or {sidecar.name} cannot be read ({type(e).__name__}: {e}). "
                  f"Nothing was changed. {what} (embeds every paper again, billed).")
            return 1
    elif rebuild:
        print("--rebuild: starting from scratch")
    else:
        print("No existing index found, building from scratch")

    changed = False  # save only when there is something to save
    to_index: list[tuple[Path, str, str]] = []
    for p in papers:
        current = body_hash(p)
        prior = indexed.get(p.name)
        if prior is None:
            to_index.append((p, current, "new"))
        elif prior["body"] != current:
            to_index.append((p, current, "changed"))
        elif not prior["dockey"] and file_key(p) in docs.docs:
            prior["dockey"] = file_key(p)
            changed = True

    names = {p.name for p in papers}
    gone = [name for name in indexed if name not in names]
    if gone and (not papers or (len(indexed) >= 100 and len(gone) * 2 > len(indexed))):
        really = "run --rebuild" if papers else f"delete {INDEX_DIR}"
        print(f"ERROR: {len(gone)} of {len(indexed)} indexed papers are not in {VAULT_DIR}. "
              f"Index left unchanged. Check VAULT_DIR; if the papers really are gone, {really}.")
        return 1

    superseded: set[str] = set()
    for name in gone:
        superseded.add(indexed.pop(name)["dockey"])
        print(f"GONE {name}")
        changed = True

    new_count = sum(1 for _, _, r in to_index if r == "new")
    changed_count = sum(1 for _, _, r in to_index if r == "changed")
    print(f"To index: {len(to_index)} ({new_count} new, {changed_count} body-changed)\n")

    errors = []

    for i, (paper_path, current_hash, reason) in enumerate(to_index, 1):
        tag = "NEW " if reason == "new" else "CHGD"
        print(f"[{i:3d}/{len(to_index)}] {tag} {paper_path.name[:60]}")
        try:
            citation = make_citation(parse_yaml_frontmatter(paper_path), paper_path.stem)
            key = file_key(paper_path)
            await docs.aadd(
                paper_path,
                citation=citation,
                dockey=key,
                settings=SETTINGS,
            )
            # PaperQA2 hides deleted keys from every search. A paper restored
            # with identical text gets its old key back, so clear it.
            docs.deleted_dockeys.discard(key)
            if reason == "changed":
                superseded.add(indexed[paper_path.name]["dockey"])
            indexed[paper_path.name] = {"body": current_hash, "dockey": key}
            changed = True
        except Exception as e:
            print(f"          ERROR: {e}")
            errors.append((paper_path.name, str(e)))

    removed, unidentified = remove_stale(docs, indexed, superseded)
    changed = changed or removed > 0

    if not to_index and not removed:
        print("All papers already indexed at current body hash, nothing to do.")
    print(f"\nIndexed {len(to_index) - len(errors)} papers ({len(errors)} errors), "
          f"removed {removed} deleted or outdated version(s)")
    print(f"Total tracked: {len(indexed)} papers, {len(docs.texts)} text chunks")
    if errors:
        print(f"Errors ({len(errors)}):")
        for name, err in errors:
            print(f"  {name}: {err}")

    # Papers that a search finds today and would not find in the rebuilt index.
    would_miss = []
    if rebuild and INDEX_FILE.exists():
        try:
            would_miss = [n for n in load_index_sidecar() if n in names and n not in indexed]
        except ValueError:
            pass   # the old index is unusable: nothing is lost with it
    if changed or going_on:
        index_file, files_file = (PARTIAL_INDEX, PARTIAL_FILES) if would_miss else (INDEX_FILE, INDEXED_FILES)
        print(f"\nSaving index to {index_file}...")
        with replacing(index_file) as f:
            pickle.dump(docs, f)
        write_text(files_file, json.dumps(dict(sorted(indexed.items())), indent=2))
        print(f"Index size: {index_file.stat().st_size / 1024 / 1024:.1f} MB")
        if going_on and not would_miss:
            PARTIAL_INDEX.unlink()
            PARTIAL_FILES.unlink()
    if errors:
        print(f"ERROR: {len(errors)} of {len(to_index)} paper(s) could not be indexed; "
              f"they are retried on the next run")
    if unidentified:
        print(f"ERROR: the index still holds {unidentified} deleted or outdated paper version(s) from before "
              f"document keys were recorded, and answers may cite them. Run paperqa-index.py --rebuild once.")
    if would_miss:
        print(f"ERROR: the rebuild is not finished ({len(indexed)} of {len(papers)} papers). The index in use is "
              f"unchanged. Run --rebuild again to go on; what is done is not billed again.")
    if errors or unidentified:
        return 1
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(build_index()))
