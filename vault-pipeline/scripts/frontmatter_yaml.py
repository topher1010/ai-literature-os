#!/usr/bin/env python3
"""
frontmatter_yaml.py: the one frontmatter field writer shared by the scripts
that rewrite paper notes (add-paper.py, enrich-paper.py, enrich-llm.py,
upgrade-stubs.py, upgrade-preprints.py).

Every value is written on one line. Simple values stay bare, exactly as the
older per-script writers wrote them, because several scripts read frontmatter
back with line regexes (for example ^enrichment_status:\\s*(\\S+) and
^status: preprint) and re-serialising an untouched note must not change its
bytes. Anything that is not simple is written through json.dumps, which is
always a valid YAML double-quoted scalar, so a comma in an author name, a
backslash in a title or a value such as "true" or "- x" can no longer break
the YAML or change the parsed value.

What counts as simple, outside flow lists: no line breaks or control
characters, no leading or trailing space, no leading YAML indicator character,
none of : # { } (the older writers quoted those), and not a YAML keyword such
as true, null or yes. Inside a flow list ([a, b]) an item must contain none of
, [ ] { } and no ": " or " #", and must not end with a colon.

Per key, as before: title and key_findings items are always quoted; authors
and subtopics items are bare when simple; tags and any other list items are
always quoted; related_papers items (legacy field, which a user may fill with
links) are bare when simple, and a single text value is kept as one.
"""

import datetime
import json
import re

# Control characters, YAML/Unicode line breaks, lone surrogates and the two
# non-characters a YAML reader rejects. Each run becomes one space.
_BREAKS_RE = re.compile('[\x00-\x1f\x7f-\x9f  \ud800-\udfff￾￿]+')
_START_INDICATORS = set("-?:,[]{}#&*!|>'\"%@`")
_ALWAYS_QUOTE_CHARS = set(":#{}")
_FLOW_CHARS = set(",[]{}")
_YAML_WORDS = {"true", "false", "yes", "no", "on", "off", "null", "y", "n",
               "~", "=", "<<"}


def scrub(val):
    """str(val) with every run of control characters or line breaks replaced
    by one space. Ordinary spaces are kept as they are."""
    return _BREAKS_RE.sub(" ", str(val))


def one_line(val):
    """Collapse control characters, line breaks and runs of spaces to single
    spaces, and strip the ends."""
    return " ".join(scrub(val).split())


def _is_plain(s, flow=False):
    if not s or s != s.strip() or s[0] in _START_INDICATORS:
        return False
    if s.lower() in _YAML_WORDS:
        return False
    if flow:
        # The older writers left flow items bare whatever they held, so match
        # YAML's own limits here: "P:C ratio" stays bare, "a: b" does not.
        if any(c in _FLOW_CHARS for c in s) or ": " in s or " #" in s or s.endswith(":"):
            return False
    elif any(c in _ALWAYS_QUOTE_CHARS for c in s):
        return False
    return True


def yaml_scalar(val, flow=False):
    """A one-line YAML scalar for a string value: bare when simple, otherwise
    JSON-quoted."""
    s = scrub(val)
    if _is_plain(s, flow):
        return s
    return json.dumps(s, ensure_ascii=False)


def quoted(val):
    """Always JSON-quoted, one line (titles, key findings, tags)."""
    return json.dumps(scrub(val), ensure_ascii=False)


def flow_item(v, always_quote=False):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False, default=str)
    if always_quote:
        return quoted(v)
    return yaml_scalar(v, flow=True)


def append_field(lines, key, val):
    """Append the YAML line(s) for one frontmatter field to lines."""
    if key == "title":
        lines.append(f"title: {quoted(val)}")
    elif key in ("authors", "subtopics"):
        if isinstance(val, list):
            lines.append(f"{key}: [{', '.join(flow_item(v) for v in val)}]")
        else:
            lines.append(f"{key}: {yaml_scalar(val)}")
    elif key in ("key_findings", "related_papers"):
        if isinstance(val, list) and val:
            lines.append(f"{key}:")
            for item in val:
                if key == "key_findings":
                    lines.append(f"  - {quoted(item)}")
                else:
                    lines.append(f"  - {yaml_scalar(item) if isinstance(item, str) else item}")
        elif key == "related_papers" and isinstance(val, str) and val.strip():
            lines.append(f"{key}: {yaml_scalar(val)}")
        else:
            lines.append(f"{key}: []")
    elif isinstance(val, bool):
        lines.append(f"{key}: {'true' if val else 'false'}")
    elif isinstance(val, (int, float, datetime.date)):
        lines.append(f"{key}: {val}")
    elif isinstance(val, list):
        lines.append(f"{key}: [{', '.join(flow_item(v, always_quote=True) for v in val)}]")
    elif isinstance(val, dict):
        lines.append(f"{key}: {json.dumps(val, ensure_ascii=False, default=str)}")
    else:
        lines.append(f"{key}: {yaml_scalar(val)}")


# ── Editing a note that the user may also have edited ─────────────────────────
#
# A field can be written on one line, as a block list (how Obsidian writes
# lists), across several lines, or not at all, so a line regex cannot replace
# it. These functions need PyYAML and raise ValueError, with a reason, for a
# note that should be left alone.

NOTE_RE = re.compile(r'^---\s*\n(.*?)\n---', re.DOTALL)


def load_note(path):
    """(frontmatter text, everything after it) of a note whose frontmatter is
    valid YAML."""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(f"not UTF-8 text ({e.reason} at byte {e.start})") from e
    m = NOTE_RE.match(text)
    if not m:
        raise ValueError("no frontmatter found")
    _field_nodes(m.group(1))
    return m.group(1), text[m.end():]


def _field_nodes(fm_text):
    """[(name, first line)] of the top-level fields, in order."""
    import yaml
    try:
        root = yaml.compose(fm_text, Loader=yaml.BaseLoader)
    except yaml.YAMLError as e:
        raise ValueError(f"frontmatter is not valid YAML: {one_line(e)}") from e
    if not isinstance(root, yaml.MappingNode) or root.flow_style \
            or not all(isinstance(key, yaml.ScalarNode) for key, _ in root.value):
        raise ValueError("frontmatter is not a list of `name: value` lines")
    fields = [(key.value, key.start_mark.line) for key, _ in root.value]
    names = [name for name, _ in fields]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ValueError(f"frontmatter has the same field twice: {', '.join(twice)}")
    return fields


def field_values(fm_text):
    """The frontmatter as a dict. Every value is a string, list or dict exactly
    as written; nothing is turned into a date or a number."""
    import yaml
    try:
        return yaml.load(fm_text, Loader=yaml.BaseLoader)
    except yaml.YAMLError as e:
        raise ValueError(f"frontmatter cannot be read: {one_line(e)}") from e


def listed_words(value):
    """A tags-like field as a list of strings: a list, `a, b`, or empty."""
    if value is None:
        return []
    items = value.split(",") if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        raise ValueError("tags is not a plain list")
    return [i.strip() for i in items if i.strip() not in ("", "~", "null")]


def replace_fields(fm_text, blocks):
    """Replace whole fields, however they are written, with `blocks`
    {name: YAML line(s)}; a missing field is added at the end. The result is
    parsed again, and refused if it is not valid or if any other field changed."""
    lines = fm_text.split("\n")
    fields = _field_nodes(fm_text)
    ends = [line for _, line in fields[1:]] + [len(lines)]
    for (name, start), end in reversed(list(zip(fields, ends))):
        if name in blocks:
            while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
                end -= 1   # blank lines and comments before the next field stay
            lines[start:end] = [blocks[name]]
    present = {name for name, _ in fields}
    lines += [block for name, block in blocks.items() if name not in present]
    new_text = "\n".join(lines)
    _field_nodes(new_text)
    old, new = field_values(fm_text), field_values(new_text)
    if {k: v for k, v in old.items() if k not in blocks} != {k: v for k, v in new.items() if k not in blocks}:
        raise ValueError("replacing " + ", ".join(blocks) + " would change another field")
    return new_text
