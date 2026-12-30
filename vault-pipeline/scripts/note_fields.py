"""
note_fields.py: read the frontmatter fields that identify a paper, without a
YAML parser. Used by check-duplicates.py and convert-vault.py.
"""

import re
import unicodedata

# What a document says at its start, or in its title, when it is about another
# paper. (kind, pattern); kinds are the `type` values of pubmed_record.py. A
# plain word counts only on a line of its own or before a colon, "to", "for",
# "on": "Correction of anaemia" and "Response to exercise" are ordinary titles.
_NOTICE_KINDS = tuple((kind, re.compile(pattern, re.IGNORECASE | re.MULTILINE)) for kind, pattern in (
    ("retraction notice", r"^\W*(?:notice of )?retraction(?: note| notice)?\W*(?:$|: |to: |of: )|\bretraction (?:note|notice)\b"),
    ("expression of concern", r"\bexpression of concern\b"),
    ("correction notice", r"\b(?:author|publisher|editorial)['\u2019]?s? correction\b|^\W*corrections?\W*(?:$|: |to: |for: |to (?:[\u201c\"']|(?-i:[A-Z])))"
                          r"|\bcorrigend(?:um|a)\b|\berrat(?:um|a)\b"),
    ("comment", r"^\W*(?:invited |editorial )?comment(?:ary)?(?:$|: | on[: ])"
                r"|^\W*(?:author'?s'? |in )?(?:reply|response)(?:$|: | to[: ](?:the |a )?(?:comment|letter|editor|[\u201c\"']))|^\W*reply to\b"),
    ("supplement", r"^\W*(?:electronic )?suppl(?:ement|ementary|emental|\.)?(?: online)? "
                   r"(?:information|materials?|data|appendix|text|methods|figures?|tables?|content)\W*(?:$|: |for\b|to\b)"
                   r"|^\W*supporting information\W*(?:$|: |for\b)|^\W*(?:online )?data supplement\b"),
))
NOTICE_TYPES = {kind for kind, _ in _NOTICE_KINDS} | {"comment", "letter", "editorial", "news"}


def notice_kind(text):
    """What a document is when it is about another paper ("correction notice",
    "retraction notice", "expression of concern", "comment", "supplement"), or
    None. Looks at the first 80 words: give it a title or the start of a text."""
    start = re.match(r"(?:\s*\S+){0,80}", text or "").group(0)
    start = re.sub(r"<!--.*?-->|[#*_]", " ", start)
    start = "\n".join(line.strip() for line in start.splitlines())
    return next((kind for kind, pattern in _NOTICE_KINDS if pattern.search(start)), None)


PMID_RE = re.compile(r"[1-9]\d{0,8}")
DOI_RE = re.compile(r"10\.\d{4,9}/\S+")


def scalar(val: str) -> str:
    """A one-line YAML value without its quotes or trailing comment."""
    val = val.strip()
    m = re.match(r"""(["'])(.*)\1\s*(?:#.*)?$""", val)
    if m:
        return m.group(2).replace('\\"', '"').strip()
    val = "" if val.startswith("#") else re.split(r"\s#", val, maxsplit=1)[0]
    return "" if val.strip() in ("null", "~") else val.strip().strip("\"'")


def parse_fields(fm_text: str) -> dict:
    """The frontmatter fields we care about, without a YAML parser.

    Only top-level keys count: an indented `pmid:` belongs to something else,
    such as an entry in a list of related papers. A PMID or DOI that does not
    look like one (0, unknown, N/A, a leftover template comment) is no ID at
    all. `authors` and `tags` are lists, from either [a, b] or `- a` lines."""
    fm = {
        "pmid": None, "doi": None, "type": None, "title": None,
        "full_text": False, "enrichment_status": None, "integrated": None,
        "year": None, "authors": [], "tags": [],
    }
    key = None
    for line in fm_text.splitlines():
        item = re.match(r"\s*-\s+(.*)", line)
        if item:
            if key in ("authors", "tags"):
                fm[key].append(scalar(item.group(1)))
            continue
        m = re.match(r"([A-Za-z_][\w-]*):(?:\s+(.*))?$", line)
        if not m:
            continue
        key, raw = m.group(1).lower(), (m.group(2) or "").strip()
        if key in ("authors", "tags"):
            inner = raw[1:raw.rfind("]")] if raw.startswith("[") and "]" in raw else raw
            names = re.findall(r""""[^"]*"|'[^']*'|[^,]+""", inner)
            fm[key] = [n for n in map(scalar, names) if n]
        elif key == "full_text":
            fm[key] = scalar(raw).lower() in ("true", "yes", "1")
        elif key in fm:
            fm[key] = scalar(raw) or None
    if not PMID_RE.fullmatch(fm["pmid"] or ""):
        fm["pmid"] = None
    fm["doi"] = normalize_doi(fm["doi"])
    if not DOI_RE.fullmatch(fm["doi"]):
        fm["doi"] = None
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


def surnames(authors: list[str]) -> set[str]:
    """Surnames from "First Last", "Last, First" or "Last FM", accents stripped."""
    out = set()
    for name in authors:
        name = unicodedata.normalize("NFKD", name.split(",")[0].lower())
        words = re.findall(r"[a-z]{3,}", "".join(c for c in name if not unicodedata.combining(c)))
        if words:
            out.add(words[-1])
    return out
