"""
jats_text.py: the one converter from JATS XML (PubMed Central, Europe PMC,
bioRxiv) to Markdown. Used by add-paper.py, upgrade-stubs.py and
upgrade-preprints.py.

What it keeps, in document order and once each: every abstract, all text in the
article body whether or not it sits inside a titled section (PNAS, JBC and
Science put the introduction outside one), figure legends, tables as Markdown,
boxes, lists, footnotes, equations as plain text, and appendices. A table that
does not convert is replaced by a line that says so.

What it leaves out: images, the reference list, author contributions, funding
and similar back matter, and peer-review reports published with the paper.

An element it does not know is searched for text rather than dropped.
"""

import re

# Never text of the paper. (media: only when it has no caption, see _tag.)
_SKIP = {"graphic", "inline-graphic", "media", "object-id", "alt-text", "long-desc", "sec-meta",
         "permissions", "annotation", "annotation-xml", "processing-meta", "inline-media"}
# Elements that start a block of their own, even in the middle of a paragraph.
_BLOCKS = {"p", "sec", "fig", "fig-group", "table-wrap", "table-wrap-group", "table", "list", "def-list",
           "boxed-text", "disp-quote", "disp-formula", "disp-formula-group", "supplementary-material",
           "statement", "verse-group", "fn-group", "app", "app-group", "array", "speech"}
_BACK_KEEP = re.compile(r"availab|method|appendi|abbreviat|glossary", re.IGNORECASE)
_MIN_FULL_TEXT_WORDS = 150   # beyond the abstract; a short letter has more


def _tag(el):
    tag = el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""
    # A video with a legend is treated like a figure.
    return "fig" if tag == "media" and any(c.tag == "caption" for c in el) else tag


def _find(el, tag):
    return next((c for c in el if _tag(c) == tag), None)


def _squeeze(text):
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"\s+([,.;:)\]])(?=\s|$)", r"\1", text)


# ── Text inside a line ────────────────────────────────────────────────────────

def _tex(text):
    """The formula in a tex-math element, without the LaTeX document around it."""
    m = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", text, re.DOTALL)
    return (m.group(1) if m else text).strip().strip("$").strip()


def _math(el):
    """MathML as plain text. Fractions, powers and indices must stay visible:
    without them 10 to the power of 3 reads as 103."""
    tag, parts = _tag(el), [_math(c) for c in el if _tag(c) not in _SKIP]
    wrap = lambda s: s if len(s) < 2 or s.isalnum() else f"({s})"
    if tag == "mfrac" and len(parts) == 2:
        return f"{wrap(parts[0])}/{wrap(parts[1])}"
    if tag in ("msup", "mover") and len(parts) == 2:
        return f"{parts[0]}^{wrap(parts[1])}" if tag == "msup" else "".join(parts)
    if tag in ("msub", "munder") and len(parts) == 2:
        return f"{parts[0]}_{wrap(parts[1])}"
    if tag in ("msubsup", "munderover") and len(parts) == 3:
        return f"{parts[0]}_{wrap(parts[1])}^{wrap(parts[2])}"
    if tag == "msqrt":
        return f"sqrt({''.join(parts)})"
    if tag == "mtr":
        return " ".join(parts) + "; "
    return (el.text or "").strip() + "".join(parts)


def _formula(el):
    """One version of a formula. Publishers often give the same one twice, as
    TeX and as MathML."""
    found = {_tag(e): e for e in reversed(list(el.iter()))}
    if "math" in found:
        text = _math(found["math"])
    elif "tex-math" in found:
        text = _tex("".join(found["tex-math"].itertext()))
    else:
        text = "".join(_inline(c) + (c.tail or "") for c in el if _tag(c) != "label")
        text = (el.text or "") + text
    return _squeeze(text) or "[formula shown as an image in the source]"


def _inline(el, cited=False):
    """Text of an element that sits inside a line, exactly as spaced in the source."""
    tag = _tag(el)
    if tag in _SKIP or not tag:
        return ""
    if tag in ("inline-formula", "disp-formula", "math", "tex-math"):
        return _tex("".join(el.itertext())) if tag == "tex-math" else _formula(el)
    if tag == "break":
        return " "
    cites = tag == "xref" and el.get("ref-type") == "bibr"
    inner = (el.text or "") + "".join(_inline(c, cited or cites) + (c.tail or "") for c in el)
    if tag == "fn":
        label = _find(el, "label")
        text = _squeeze(inner)
        return f" (footnote: {text[len(_squeeze(_inline(label))):].strip() if label is not None else text})"
    if tag == "sup" and inner.strip():
        if cited or any(_tag(c) == "xref" and c.get("ref-type") == "bibr" for c in el.iter()):
            return f"[{inner.strip()}]"            # a reference number, not a power
        # 10^-3 and 5^a, where the plain text would read 10-3 and 5a. Forms that
        # are read and searched without it stay plain: Ca2+, CD4+, 1st.
        if re.fullmatch(r"[+\-\u2212\u2013]?\d+|(?!st$|nd$|rd$|th$)[a-z*\u2020\u2021\u00a7]{1,2}", inner.strip()):
            return f"^{inner.strip()}"
    return inner


def inline_text(el):
    """An element's whole text on one line, markup removed."""
    return _squeeze((el.text or "") + "".join(_inline(c) + (c.tail or "") for c in el))


# ── Tables ────────────────────────────────────────────────────────────────────

def _rows(parent):
    """Table rows as lists of cell text, with merged cells filled in: a cell that
    spans rows or columns is repeated, so that each row reads on its own. None
    if the rows do not fit together."""
    grid, hanging = [], {}   # hanging: column -> [rows left, text]
    for tr in (e for e in parent.iter() if _tag(e) == "tr"):
        row, cells = {}, [c for c in tr if _tag(c) in ("td", "th")]
        for col in list(hanging):
            row[col] = hanging[col][1]
            hanging[col][0] -= 1
            if not hanging[col][0]:
                del hanging[col]
        col = 0
        for cell in cells:
            if any(_tag(e) == "table" for e in cell.iter()):
                return None
            while col in row:
                col += 1
            try:
                wide, tall = int(cell.get("colspan") or 1), int(cell.get("rowspan") or 1)
            except ValueError:
                return None
            text = _squeeze(" ".join(_flat(cell)))
            for c in range(col, col + max(1, wide)):
                if c in row:
                    return None
                # A merged row in the table body is a sub-heading: once is enough.
                row[c] = text if c == col or _tag(cell) == "th" or wide < len(cells) else ""
                if tall > 1:
                    hanging[c] = [tall - 1, row[c]]
            col += max(1, wide)
        if row:
            if sorted(row) != list(range(len(row))):
                return None
            grid.append([row[c] for c in sorted(row)])
    return grid


def _table(table):
    """A table as Markdown, or None if it does not convert cleanly."""
    heads, bodies = [], []
    for part in table:
        (heads if _tag(part) == "thead" else bodies).append(part) if _tag(part) != "col" else None
    if not heads and not any(_tag(b) == "tbody" for b in bodies):
        bodies = [table]
    head, body = [], []
    for source, target in ((heads, head), (bodies, body)):
        for part in source:
            rows = _rows(part)
            if rows is None:
                return None
            target += rows
    if not head and body:
        head, body = body[:1], body[1:]
    width = {len(r) for r in head + body}
    if len(width) != 1 or not any(any(r) for r in head + body):
        return None
    # Several header rows become one: "Group / Mean".
    names = [" / ".join(dict.fromkeys(c for c in column if c)) for column in zip(*head)]
    lines = ["| " + " | ".join(c.replace("|", "\\|") for c in r) + " |" for r in [names, *body]]
    return "\n".join([lines[0], "|" + " --- |" * len(names), *lines[1:]])


# ── Blocks ────────────────────────────────────────────────────────────────────

def _flat(el):
    """The paragraphs under an element, without any structure."""
    out = []
    _blocks(el, out, 6, flat=True)
    return out


def _heading(el):
    label, title = _find(el, "label"), _find(el, "title")
    parts = [_squeeze(_inline(e)) for e in (label, title) if e is not None]
    return " ".join(p for p in parts if p)


def _captioned(el, out, depth):
    """Figure, table, box or supplement: label and caption first, then content."""
    tag, label, caption = _tag(el), _find(el, "label"), _find(el, "caption")
    name = _squeeze(_inline(label)) if label is not None else ""
    title = _heading(caption) if caption is not None else _heading(el) if tag == "boxed-text" else ""
    text = [p for c in caption if _tag(c) not in ("title", "label") for p in _flat_one(c)] if caption is not None else []
    lead = f"**{name}** " if name else ""
    first = _squeeze(lead + " ".join(filter(None, [title, *text])))
    if first:
        out.append(first)
    tables = [e for e in el.iter() if _tag(e) == "table"] if tag == "table-wrap" else []
    if tag == "table-wrap":
        for table in tables:
            out.append(_table(table) or
                       f"[{name or 'Table'} left out: its layout does not convert to plain text. See the original paper.]")
        if not tables:
            out.append(f"[{name or 'Table'} left out: it is an image in the source. See the original paper.]")
    for child in el:
        inside_table = tables and (_tag(child) in ("table", "alternatives"))
        if _tag(child) not in ("label", "caption") and not inside_table \
                and not (_tag(child) == "title" and tag == "boxed-text" and caption is None):
            _block(child, out, depth)


def _flat_one(el):
    out = []
    _block(el, out, 6, flat=True)
    return out


def _list(el, out, depth, indent=""):
    title = _heading(el)
    if title:
        out.append(f"**{title}**")
    lines = []
    for i, item in enumerate((c for c in el if _tag(c) == "list-item"), 1):
        label = _find(item, "label")
        mark = _squeeze(_inline(label)) if label is not None else ""
        mark = f"- {mark}" if mark else f"{i}." if el.get("list-type") == "order" else "-"
        parts = []
        for child in item:
            if _tag(child) == "list":
                sub = []
                _list(child, sub, depth, indent + "  ")
                parts += [("sub", s) for s in sub]
            elif _tag(child) != "label":
                parts += [("text", p) for p in _flat_one(child)]
        text = " ".join(p for kind, p in parts if kind == "text")
        lines.append(f"{indent}{mark} {text}".rstrip())
        lines += [p for kind, p in parts if kind == "sub"]
    if lines:
        out.append("\n".join(lines))


def _blocks(el, out, depth, flat=False, skip=()):
    """Everything inside an element, in order. Text runs until something starts
    a block of its own: a paragraph may have a figure or a list in the middle."""
    line = el.text or ""
    for child in el:
        tag = _tag(child)
        if tag not in skip:
            starts_block = tag in _BLOCKS and (tag != "supplementary-material" or _find(child, "caption") is not None) \
                or tag == "fn" and _tag(el) != "p" \
                or tag not in _SKIP and tag not in ("inline-formula", "math", "fn") \
                and any(_tag(e) in ("fig", "table-wrap", "list", "p") for e in child.iter() if e is not child)
            if starts_block:
                if _squeeze(line):
                    out.append(_squeeze(line))
                line = ""
                _block(child, out, depth, flat)
            else:
                line += _inline(child) + (" " if tag == "label" else "")
        line += child.tail or ""
    if _squeeze(line):
        out.append(_squeeze(line))


def _block(el, out, depth, flat=False):
    tag = _tag(el)
    if tag in _SKIP or not tag:
        return
    if tag in ("sec", "app", "ack", "glossary"):
        title = _heading(el)
        if title:
            out.append(title if flat else f"{'#' * min(depth, 6)} {title}")
        _blocks(el, out, depth + bool(title), flat, skip=("title", "label"))
    elif tag in ("fig", "table-wrap", "boxed-text", "supplementary-material"):
        _captioned(el, out, depth)
    elif tag == "table":
        out.append(_table(el) or "[Table left out: its layout does not convert to plain text. See the original paper.]")
    elif tag == "list" and not flat:
        _list(el, out, depth)
    elif tag == "def-list":
        title = _heading(el)
        items = [": ".join(filter(None, (" ".join(_flat_one(c)) for c in d))) for d in el if _tag(d) == "def-item"]
        out += ([f"**{title}**"] if title else []) + (["\n".join(f"- {i}" for i in items if i)] if any(items) else [])
    elif tag == "disp-formula":
        label = _find(el, "label")
        out.append(_squeeze(f"{_formula(el)} {_inline(label) if label is not None else ''}"))
    elif tag not in ("p", "title", "td", "th") and any(_tag(e) in _BLOCKS for e in el.iter() if e is not el):
        part, label = [], _find(el, "label")   # a table footnote: its mark goes with its text
        _blocks(el, part, depth, flat, skip=("label",))
        if part and label is not None:
            part[0] = _squeeze(f"{_inline(label)} {part[0]}")
        out += part
    else:
        _blocks(el, out, depth, flat)


# ── The whole article ─────────────────────────────────────────────────────────

def _abstracts(article, out):
    """The main abstract, then any others (significance statement, summary)."""
    front = _find(article, "front")
    meta = _find(front, "article-meta") if front is not None else None
    found = [a for a in (meta if meta is not None else ()) if _tag(a) in ("abstract", "trans-abstract")]
    found.sort(key=lambda a: (_tag(a) == "trans-abstract", a.get("abstract-type") is not None))
    for i, abstract in enumerate(found):
        title, text = _heading(abstract), []
        for child in abstract:
            if _tag(child) == "sec":   # Background, Methods, ...
                parts = []
                _blocks(child, parts, 4, skip=("title", "label"))
                if _heading(child) and parts:
                    parts[0] = f"**{_heading(child).rstrip(':.')}:** {parts[0]}"
                text += parts
            elif _tag(child) not in ("title", "label"):
                _block(child, text, 4)
        if not text:
            continue
        if not out:
            out.append("## Abstract")
        kind = (abstract.get("abstract-type") or "").replace("-", " ").capitalize()
        if i and (title or kind):
            out.append(f"### {title or kind}")
        out += text


def jats_to_markdown(root):
    """Markdown for a JATS article, or None if it has no text at all.

    The abstracts are under "## Abstract". Body text that comes before the first
    titled section gets the heading "## Main text". Without a body, the result
    holds only the abstract; see is_full_text()."""
    article = root if _tag(root) == "article" else next((e for e in root.iter() if _tag(e) == "article"), root)
    out, main = [], []
    _abstracts(article, out)
    body = _find(article, "body")
    if body is not None:
        _blocks(body, main, 2)
    if main:
        for part in (p for p in article if _tag(p) in ("back", "floats-group")):
            for child in part:
                keep = _tag(part) == "floats-group" or _tag(child) in ("app", "app-group", "glossary") \
                    or _tag(child) == "sec" and _BACK_KEEP.search(_heading(child))
                if keep:
                    if _tag(part) == "floats-group" and "## Figures and tables" not in main:
                        main.append("## Figures and tables")
                    _block(child, main, 2)
        if not main[0].startswith("## "):
            main.insert(0, "## Main text")
        out += main
    return "\n\n".join(out).strip() or None


def split_sections(markdown):
    """[(heading, text)] of a paper's `## ` sections; text before the first one
    has the heading ''. Lines inside deeper sections stay with their parent."""
    parts = re.split(r"(?m)^## +(.*)$", markdown or "")
    return ([("", parts[0])] if parts[0].strip() else []) + list(zip((h.strip() for h in parts[1::2]), parts[2::2]))


def is_full_text(markdown):
    """Whether there is real text beyond the abstract. PMC sometimes returns only
    the abstract for a paper it lists as full text."""
    words = sum(len(text.split()) for heading, text in split_sections(markdown)
                if heading.lower() not in ("", "abstract", "figures and tables"))
    return words >= _MIN_FULL_TEXT_WORDS
