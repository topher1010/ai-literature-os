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
always quoted; related_papers items are written as they come (legacy field).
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
                    lines.append(f"  - {item}")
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
