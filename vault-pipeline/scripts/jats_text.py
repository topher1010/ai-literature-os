"""
jats_text.py: the one converter from JATS XML (PubMed Central, Europe PMC,
bioRxiv) to Markdown. Used by add-paper.py, upgrade-stubs.py and
upgrade-preprints.py.

What it keeps, in document order and once each: every abstract, all text in the
article body whether or not it sits inside a titled section (PNAS, JBC and
Science put the introduction outside one), figure legends, tables as Markdown,
boxes, lists, footnotes, equations as plain text, appendices, and from the end
of the paper the methods, data availability, abbreviations, figures and tables,
and (Cochrane) the study tables. A table or an equation that does not convert is replaced by a line
that says so.

What it leaves out: images, the reference list, and peer-review reports published
with the paper. Other sections at the end (acknowledgements, funding, author
contributions, ...) are left out too, and a last line gives their titles.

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
# "Figures", "Figures and Tables": author manuscripts have all legends and tables there.
_BACK_KEEP = re.compile(r"availab|data.sharing|method|appendi|abbreviat|glossary|characteristics of|data and analyses"
                        r"|^figures?\b|^tables?\b", re.IGNORECASE)
_MAX_BACK_WORDS = 10_000     # for one section at the end; study tables of a review can be ten times that
_MIN_FULL_TEXT_WORDS = 150   # beyond the abstract; a short letter has more


def _tag(el):
    tag = el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""
    # A video with a legend is treated like a figure.
    return "fig" if tag == "media" and any(c.tag == "caption" for c in el) else tag


def _find(el, tag):
    return next((c for c in el if _tag(c) == tag), None)


def _squeeze(text):
    text = re.sub(r"\s+", " ", _resolve(text)).strip()
    return re.sub(r"\s+([,.;:)\]])(?=\s|$)", r"\1", text)


# ── Raised and lowered text, and reference numbers ────────────────────────────
#
# In plain text a raised number runs into what stands before it: "0.05" and
# reference 36 become "0.0536", and 10 to the power of -3 becomes "10-3". What
# it means depends on its neighbours, so _inline() only marks it, and _resolve()
# decides when the whole line is there:
#
#   a reference     0.05.[36]   (as it is inside brackets the paper has: (36, 37))
#   a power, a mark 10^-3, m^2, x^n, 5^a, ^13C, x^(n+1)
#   a charge        Ca2+, CD4+, SO4^2-
#   lowered text    H2O, Kd, x_(i+1)
#
# A raised number that the source does not call a reference may be one, a power
# or the mark of a footnote. It stays "^12", which is what the paper shows and
# changes neither the word nor the number before it.

_SUP, _SUB, _CITE, _CITE_SUP, _END = "\ufdd0", "\ufdd1", "\ufdd2", "\ufdd3", "\ufdd4"
_MARKED = re.compile(f"([{_SUP}{_SUB}{_CITE}{_CITE_SUP}])([^{_SUP}-{_END}]*){_END}")
_DASH = "\\-\u2010\u2011\u2012\u2013\u2014\u2212"
_NUMBERS = re.compile(rf"\d{{1,4}}[a-z]?(?:(?:\s*[,;{_DASH}]\s*|\s+)\d{{1,4}}[a-z]?)*")
_BETWEEN_CITES = re.compile(rf"\s*(?:[,;{_DASH}]\s*)?")


def _unmark(text):
    return re.sub(f"[{_SUP}-{_END}]", "", text)


def _resolve(text):
    if _END not in text:
        return text
    out, tokens, at = "", [], 0
    for m in _MARKED.finditer(text):
        tokens += [("", _unmark(text[at:m.start()])), (m.group(1), m.group(2))]
        at = m.end()
    tokens.append(("", _unmark(text[at:])))
    i = 0
    while i < len(tokens):
        kind, value = tokens[i]
        i += 1
        if not kind:
            out += value
            continue
        if kind in (_CITE, _CITE_SUP):
            # "1", ",", "2", "-", "5" as separate references are one citation.
            raised = kind == _CITE_SUP
            while i + 1 < len(tokens) and tokens[i + 1][0] in (_CITE, _CITE_SUP) and _BETWEEN_CITES.fullmatch(tokens[i][1]) \
                    and _NUMBERS.fullmatch(value.strip()) and _NUMBERS.fullmatch(tokens[i + 1][1].strip()):
                value += (tokens[i][1] if tokens[i][1].strip() else ",") + tokens[i + 1][1]
                raised |= tokens[i + 1][0] == _CITE_SUP
                i += 2
            piece = _citation(out, value.strip(), raised) if value.strip() else value
        else:
            follows, text = next(((k, v) for k, v in tokens[i:] if v), ("", " "))
            after = text[0] if follows in ("", _SUB) else ""
            piece = (_raised if kind == _SUP else _lowered)(out, value.strip(), after) if value.strip() else value
        out += piece
        # What follows must not run into it either.
        after = next((v[0] for _, v in tokens[i:i + 1] if v), "")
        if kind in (_CITE, _CITE_SUP) and after.isalnum() and piece[-1:].isalnum():
            out += " "
    return out


def _citation(before, text, raised):
    last, recent = before[-1:], before[-300:]
    inside = any(recent.rfind(a) > recent.rfind(b) for a, b in ("()", "[]"))
    number = bool(_NUMBERS.fullmatch(text)) and not re.fullmatch(r"(?:1[89]|20)\d\d[a-z]?", text)
    if number:
        text = re.sub(r"(?<=\w)\s+(?=\d)", ", ", text)
    if last in ("(", "[") or not (raised or number) or inside and not raised and last in (" ", ",", ";", "\u00a0"):
        return (" " if last.isalnum() and text[0].isalnum() else "") + text
    return f"[{text}]"


def _raised(before, text, after):
    last = before[-1:]
    if re.fullmatch(r"[.,;:\u00ae\u2122\u00a9\u00b0\u00ba'\"\u2032\u2033\u2019\u201d]+", text):
        return text
    if text in ("o", "O", "0") and after in ("C", "F") and re.search(r"\d\s*$", before):
        return "\u00b0"
    if text in ("st", "nd", "rd", "th") and last.isdigit() or re.fullmatch(rf"[+{_DASH}]+", text) and re.match(r"[\w)\]]", last):
        return text
    if re.fullmatch(r"\d\+", text) and re.match(r"[^\W\d_]|\]", last):
        return text                                       # Ca2+
    simple = re.fullmatch(rf"[+{_DASH}]?\d+(?:[.\u00b7]\d+)?[+{_DASH}]?|\w+|[*\u2217\u2020\u2021\u00a7\u00b6#]+", text)
    piece = f"^{text}" if simple else f"^({text})"
    isotope = text.isdigit() and after.isupper()
    return piece + (" " if last.isalnum() and after.isalnum() and piece[-1].isalnum() and not isotope else "")


def _lowered(before, text, after):
    if not re.fullmatch(r"\w+|\d+/\d+|\w+\.\w+", text):
        piece = f"_({text})"
    else:
        piece = f"_{text}" if before[-1:].isdigit() else text
    return piece + (" " if piece[-1].isdigit() and after.isdigit() else "")


# ── Equations ─────────────────────────────────────────────────────────────────

_LEFT_OUT = "[equation left out: it cannot be written in one line. See the original paper.]"
_ACCENTS = {"^": "hat", "\u0302": "hat", "\u02c6": "hat", "\u00af": "bar", "\u0304": "bar", "\u0305": "bar", "_": "bar",
            "\u203e": "bar", "\u02c9": "bar", "~": "tilde", "\u02dc": "tilde", "\u0303": "tilde", "\u223c": "tilde",
            "\u2192": "vec", "\u20d7": "vec", "\u02d9": "dot", ".": "dot", "\u0307": "dot", "\u00a8": "ddot", "\u0308": "ddot",
            "\u2015": "bar", "\u2212": "bar", "-": "bar", "\u2013": "bar", "\u2014": "bar", "\u2500": "bar", "\u0332": "bar",
            "\u02c7": "check", "\u030c": "check", "\u02d8": "breve"}
_BIG = set("\u2211\u220f\u222b\u222c\u222d\u222e\u22c3\u22c2\u2210\u2a00\u2a01\u2a02\u22c1\u22c0\u00d7")
_ARROWS = set("\u2192\u2190\u2194\u27f6\u27f5\u27f7\u21cc\u21cb\u21d2\u21d4\u27f9")


class _Unsafe(Exception):
    """An equation that would mean something else in one line of text."""


def _tex(text):
    """The formula in a tex-math element, without the LaTeX document around it."""
    m = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", text, re.DOTALL)
    return (m.group(1) if m else text).strip().strip("$").strip()


def _group(text):
    """In brackets, unless it is one name or number or already in brackets.
    A part with half a pair of brackets, as in "(a + b)²" where the source puts
    the 2 on the ")", is left as it is: the other half stands next to it."""
    if re.fullmatch(r"[^\W_]+|\d+[.,]\d+|\u221e|[\u2032*\u2020]+", text):
        return text
    if any(text.count(a) != text.count(b) for a, b in ("()", "[]", "{}")):
        return text
    if text[:1] + text[-1:] in ("()", "[]", "\u27e8\u27e9"):
        depth = 0
        for i, c in enumerate(text):
            depth += (c == text[0]) - (c == text[-1])
            if not depth:
                if i == len(text) - 1:
                    return text
                break
    return f"({text})"


def _row(parts):
    """Join the parts of a formula. Two things next to each other are multiplied,
    so they are kept apart, and a fraction next to one is put in brackets."""
    parts = [(t, k) for t, k in parts if t.strip()]
    commas = sum(t == "," for t, _ in parts)
    out = ""
    for i, (text, kind) in enumerate(parts):
        before = parts[i - 1] if i else ("", "op")
        after = parts[i + 1] if i + 1 < len(parts) else ("", "op")
        if kind == "table" and before[0] in ("(", "[", "{"):    # the source has its brackets
            text = text[1:-1] if after[0] in (")", "]", "}") else text[1:]
        if kind == "frac" and (before[1] != "op" or after[1] != "op" or before[0][-1:] in ("/", "^", "\u00f7")
                               or after[0][:1] in _BIG - {"\u00d7"} | set("([{|\u2016\u2225\u27e8/\u2207\u2202\u0394\u2206\u25b3\u221a")):
            text = f"({text})"
        both_digits = out[-1:].isdigit() and text[:1].isdigit() and before[1] == kind == "num"
        if out and re.match(r"[\w)\]}|]", out[-1]) and re.match(r"[\w\u221a\u2211\u220f\u222b\u2202\u2207\u221e]", text) \
                and before[1] != "op" and not both_digits and not out.endswith(" "):
            out += " "
        out += text
        # "(121,121)" would read as one number. "1,000" is one.
        if text == "," and before[1] == after[1] == "num" and not (
                commas == 1 and re.fullmatch(r"\d{3}", after[0]) and (i < 2 or parts[i - 2][0] not in ("(", "[", "{"))):
            out += " "
    return out


def _math(el):
    """MathML as (text, kind); kind is 'num', 'name', 'op', 'frac' or 'row'.
    Raises _Unsafe for a layout that has no safe form in one line."""
    tag = _tag(el)
    children = [c for c in el if _tag(c) and _tag(c) not in ("annotation", "annotation-xml", "mprescripts", "none", "mphantom")]
    if tag in ("mi", "mn", "mo", "mtext", "ms"):
        if children:
            raise _Unsafe
        text = re.sub(r"[\u2061\u2063\u2064\u200b\ufeff]", "", el.text or "").replace("\u2062", " ")
        text = re.sub(r"\s+", " ", text) if tag in ("mtext", "ms") else text.strip()
        if tag == "mo" and not text:
            return " " if "\u2062" in (el.text or "") else "", "op"
        # cos, max, ... are names, also where the source calls them operators.
        return text, "num" if tag == "mn" else "op" if tag == "mo" and not re.search(r"[^\W\d_]{2}", text) else "name"
    if tag == "mspace":
        return " ", "op"
    if tag == "semantics" or tag == "maction":
        return _math(children[0]) if children else ("", "op")
    if tag in ("math", "mrow", "mstyle", "mpadded", "mtd"):
        parts = [_math(c) for c in children]
        full = [p for p in parts if p[0].strip()]
        if tag == "math" and len(full) == 1 and full[0][1] == "table":
            return full[0][0][1:-1], "row"
        return full[0] if len(full) == 1 else (_row(parts), "row")
    if tag == "mfenced":
        inside = [_math(c) for c in children]
        # Some publishers put a whole formula in here, with its own operators.
        if len(inside) == 1 or any(_tag(c) == "mo" for c in children):
            inside = [(t[1:-1], "row") if k == "table" else (t, k) for t, k in inside]
            return _row([(el.get("open", "("), "op"), *inside, (el.get("close", ")"), "op")]), "row"
        inside = [t for t, _ in inside]
        marks = re.sub(r"\s", "", el.get("separators", ",")) or ""
        text = "".join(t + ((marks[min(i, len(marks) - 1)] + " " if marks else " ") if i < len(inside) - 1 else "")
                       for i, t in enumerate(inside))
        return f"{el.get('open', '(')}{text}{el.get('close', ')')}", "row"
    if tag == "msqrt":
        return f"sqrt({_row([_math(c) for c in children])})", "name"
    if tag == "menclose":
        if el.get("notation", "") not in ("", "box", "roundedbox", "circle", "none"):
            raise _Unsafe
        return _row([_math(c) for c in children]), "row"
    if tag == "mtable":
        return f"{{{_matrix(el)}}}", "table"
    if tag == "mmultiscripts":
        return _isotope(el), "name"

    parts = [_math(c) for c in children]
    if tag == "mfrac" and len(parts) == 2:
        if re.fullmatch(r"0\w*", el.get("linethickness", "")):
            return f"binom({parts[0][0]}, {parts[1][0]})", "name"
        return f"{_group(parts[0][0])}/{_group(parts[1][0])}", "frac"
    if tag == "mroot" and len(parts) == 2:
        return f"root({parts[1][0]}, {parts[0][0]})", "name"
    if tag in ("mover", "munder") and len(parts) == 2 and parts[1][0] in _ACCENTS:
        return f"{'under' if tag == 'munder' else ''}{_ACCENTS[parts[1][0]]}({parts[0][0]})", "name"
    limits = parts and (parts[0][0].strip() in _BIG | _ARROWS or re.fullmatch(r"(?:arg\s*)?(?:lim|max|min|sup|inf|limsup|liminf)", parts[0][0].strip()))
    if tag == "mover" and not limits or tag in ("munder", "munderover") and not limits:
        raise _Unsafe
    if tag in ("msup", "msub", "msubsup", "munder", "mover", "munderover") and len(parts) == (3 if "sub" in tag and "sup" in tag or tag == "munderover" else 2):
        base, kind = parts[0]
        if len(base) > 1 and (kind in ("frac", "row") or kind == "name" and re.search(r"[^\w()'\u2032 ]", base)
                              and not re.fullmatch(r"\w+\(.*\)", base)):
            base = _group(base)
        marks = {"msup": "^", "mover": "^", "msub": "_", "munder": "_"}.get(tag, "_^")
        text = base
        for mark, (script, _) in zip(marks, parts[1:]):
            script = script.strip()
            if script == "\u00b0":
                text += script
            elif script:
                simple = re.fullmatch(rf"[{_DASH}+]?[^\W_]+|[*\u2217\u2032\u2020\u221e]", script)
                whole = _group(script)
                half = whole == script and any(script.count(a) != script.count(b) for a, b in ("()", "[]", "{}"))
                text += mark + (script if simple or half else whole if whole[:1] == "(" and whole[-1:] == ")" else f"({script})")
        return text, "op" if kind == "op" and not re.search(r"\w", base) and base.strip() not in _BIG | set("\u2202\u2207") and base[:1] not in ")]}|" else "name"
    raise _Unsafe


def _matrix(el):
    rows = []
    for tr in (c for c in el if _tag(c) in ("mtr", "mlabeledtr")):
        cells = [_math(c)[0].strip() for c in tr if _tag(c) == "mtd"]
        rows.append(cells[1:] if _tag(tr) == "mlabeledtr" else cells)

    # Lines of one derivation, set in columns so that the "=" line up, are read
    # straight through; anything else is a matrix or a list of cases.
    aligned = any(re.match(r"[=<>\u2264\u2265\u2248+\u2212]", c) for r in rows for c in r[1:]) or \
        any(re.search(r"[=<>\u2264\u2265\u2248]$", c) for r in rows for c in r[:-1])
    if any(_tag(e) == "mtable" for r in el for e in r.iter()):
        # A matrix or cases inside a derivation. Inside another matrix, the rows
        # of the two could not be told apart.
        if not aligned and max(map(len, rows)) > 1:
            raise _Unsafe
    return "; ".join((" " if aligned else ", ").join(c for c in r if c) for r in rows if any(r))


def _isotope(el):
    kids = [c for c in el if _tag(c) not in ("", "annotation")]
    names = [_tag(c) for c in kids]
    at = names.index("mprescripts") if "mprescripts" in names else len(kids)
    text = _group(_math(kids[0])[0])
    value = lambda c: "" if _tag(c) == "none" else _math(c)[0]
    front = ""
    for (sub, sup) in zip(kids[at + 1::2], kids[at + 2::2]):
        front += (f"^{_group(value(sup))}" if value(sup) else "") + (f"_{_group(value(sub))}" if value(sub) else "")
    if front and value(kids[at + 1]):
        front += " "
    for (sub, sup) in zip(kids[1:at:2], kids[2:at:2]):
        text += (f"_{_group(value(sub))}" if value(sub) else "") + (f"^{_group(value(sup))}" if value(sup) else "")
    return front + text


def _formula(el):
    """One version of a formula. Publishers often give the same one twice, as
    TeX and as MathML. TeX is kept as it is when the MathML has no safe form."""
    found = {_tag(e): e for e in reversed(list(el.iter()))}
    tex = _tex("".join(found["tex-math"].itertext())) if "tex-math" in found else ""
    if "math" in found:
        try:
            text = _math(found["math"])[0]
        except _Unsafe:
            text = tex or _LEFT_OUT
    elif tex:
        text = tex
    else:
        text = "".join(_inline(c) + (c.tail or "") for c in el if _tag(c) != "label")
        text = (el.text or "") + text
    return _squeeze(text) or "[equation left out: it is an image in the source. See the original paper.]"


# ── Text inside a line ────────────────────────────────────────────────────────

def _inline(el):
    """Text of an element that sits inside a line, spaced as in the source, with
    raised text, lowered text and references marked for _resolve()."""
    tag = _tag(el)
    if tag in _SKIP or not tag:
        return ""
    if tag in ("inline-formula", "disp-formula", "math", "tex-math"):
        return _tex("".join(el.itertext())) if tag == "tex-math" else _formula(_wrap(el) if tag == "math" else el)
    if tag == "break":
        return " "
    inner = (el.text or "") + "".join(_inline(c) + (c.tail or "") for c in el)
    if tag == "xref":
        kind = el.get("ref-type")
        if kind == "bibr":
            return (_CITE_SUP if _SUP in inner else _CITE) + _unmark(inner) + _END
        if kind in ("fn", "table-fn", "aff", "corresp", "author-notes") and _SUP not in inner \
                and re.fullmatch(r"\s*(?:\d+|[a-z*]{1,2})\s*", inner):
            return _SUP + inner + _END      # the mark of a footnote
        return inner
    if tag == "fn":
        label = _find(el, "label")
        text = _squeeze(inner)
        return f" (footnote: {text[len(_squeeze(_inline(label))):].strip() if label is not None else text})"
    if tag == "sup":
        return (_CITE_SUP if _CITE in inner or _CITE_SUP in inner else _SUP) + _unmark(inner) + _END
    if tag == "sub":
        return _SUB + _unmark(inner) + _END
    return inner


def _wrap(el):
    """An element as the only child of a list-like parent, for _formula()."""
    from xml.etree.ElementTree import Element
    parent = Element("inline-formula")
    parent.append(el)
    return parent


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
    if tag in ("sec", "app", "ack", "glossary", "notes"):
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


def _back(part, out, left_out):
    """What is kept from the end of the paper. The titles of the rest go into left_out."""
    for child in part:
        tag, title = _tag(child), _heading(child)
        if tag == "notes" and not title and not _BACK_KEEP.search(child.get("notes-type", "")):
            _back(child, out, left_out)     # only holds other sections together
        elif tag in ("app", "app-group") or tag in ("sec", "notes", "glossary") \
                and (tag == "glossary" or _BACK_KEEP.search(title or child.get("notes-type", ""))):
            kept = []
            _block(child, kept, 2)
            words = sum(len(k.split()) for k in kept)
            if words > _MAX_BACK_WORDS and tag != "app-group" and tag != "app":
                kept = [f"[{title} left out: {words:,} words. See the original paper.]"]
            out += kept
        elif title and tag != "ref-list" or tag == "ack":
            left_out.append((title or "Acknowledgements").rstrip(":."))


class PaperText(str):
    """Markdown that also carries, as `source`, the plain text of the XML it was
    made from, so that a script can tell what in an older note came from there
    (text_compare.py). First line: everything. Then every short line and element
    by itself."""
    source = ""


def _plain_text(root):
    text = "".join(root.itertext())
    lines = [line.strip() for line in text.splitlines()]
    lines += (" ".join("".join(e.itertext()).split()) for e in root.iter() if isinstance(e.tag, str))
    return "\n".join([" ".join(text.split()), *dict.fromkeys(t for t in lines if t and len(t) <= 300)])


def article_root(xml):
    """The parsed answer of a server that was asked for an article. Raises
    ValueError when it is anything else, an error page for example: that says
    nothing about whether the article exists. PMC's own "not available" message
    (<Reply error=...>, <pmc-articleset/> without an article) is an answer."""
    from xml.etree import ElementTree
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as e:
        raise ValueError(f"the answer is not XML: {' '.join(xml.split())[:60]!r}") from e
    if _tag(root) not in ("article", "pmc-articleset") and all(_tag(e) not in ("article", "Reply") for e in root.iter()):
        raise ValueError(f"the answer is not an article but <{_tag(root)}>")
    return root


def jats_to_markdown(root):
    """Markdown for a JATS article (a PaperText), or None if it has no text at all.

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
        left_out = []
        for part in (p for p in article if _tag(p) in ("back", "floats-group")):
            if _tag(part) == "back":
                _back(part, main, left_out)
                continue
            if len(part) and "## Figures and tables" not in main:
                main.append("## Figures and tables")
            for child in part:
                _block(child, main, 2)
        if left_out:
            main.append(f"[Left out from the end of the paper: {'; '.join(dict.fromkeys(left_out))}.]")
        if not main[0].startswith("## "):
            main.insert(0, "## Main text")
        out += main
    text = PaperText("\n\n".join(out).strip())
    text.source = _plain_text(article)
    return text or None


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
