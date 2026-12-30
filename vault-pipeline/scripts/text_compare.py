"""
text_compare.py: what would be lost if a paper's text were replaced?

A better source is not always a better text: PMC versions can lack a table, and
a user may have written in the note. Every script that replaces a body asks
keeps_content() first. The note stays as it is when it holds anything, even one
word, that the source does not account for (unaccounted), or when something of
substance would be missing afterwards (would_lose).

Texts are compared as runs of 12 letters and digits with everything else taken
out, so spacing, line breaks, hyphenation and markup do not matter. Measured on
the same 135 open-access papers converted by two versions of the converter, 37 of
6,065 paragraphs were under 70% found again, all of them equations.
"""

import re

from safe_write import is_unedited

_RUN = 12
# Parts whose loss does not matter: a PMC version has none of them.
_MINOR = re.compile(
    r"^(\d+[.)]?\s*)*(references?|bibliography|literature cited|acknowledge?ments?|author|fund|financial|conflicts?|"
    r"competing|declaration|disclosure|supporting|supplement|supplementary|additional|abbreviations?|key ?words?|"
    r"correspond|orcid|publisher|open access|licen|copyright|ethic|institutional|informed|consent|peer review|"
    r"footnotes?|highlights|graphical|in brief|article info|received|cite)", re.IGNORECASE)
_MIN_SECTION_WORDS = 60


def _squash(text):
    text = re.sub(r"\\documentclass.*?\\end\{document\}|\\begin\{document\}.*?\\end\{document\}", "", text, flags=re.DOTALL)
    return re.sub(r"[\W_]+", "", text.lower())


def text_runs(text):
    """The runs of a text, for share_found()."""
    s = _squash(text)
    return {s[i:i + _RUN] for i in range(len(s) - _RUN + 1)}


def share_found(part, runs):
    """Share of `part` that is among the `runs` of another text (0 to 1)."""
    s = _squash(part)
    mine = [s[i:i + _RUN] for i in range(0, len(s) - _RUN + 1, 3)]
    return sum(r in runs for r in mine) / len(mine) if mine else 1.0


def _sections(text):
    """[(heading, text)] at every heading level; each piece of text appears once."""
    parts = re.split(r"(?m)^#{1,6}\s+(.*)$", text)
    return [("", parts[0])] + list(zip((h.strip(" *#") for h in parts[1::2]), parts[2::2]))


def _main_text(text):
    """Without the reference list and other minor parts, with or without headings."""
    text = "\n".join(t for h, t in _sections(text) if not _MINOR.match(h))
    return re.split(r"(?mi)^\W*(?:references|bibliography|literature cited)\W*$", text)[0]


def _tables(text):
    return re.findall(r"(?m)(?:^\|.*\n?){3,}", text)


def would_lose(old, new):
    """Reasons, in words, why replacing `old` with `new` would lose content."""
    runs, reasons = text_runs(new), []
    for heading, text in _sections(old):
        prose = re.sub(r"(?m)^\|.*$", "", text)
        if heading and not _MINOR.match(heading) and len(prose.split()) >= _MIN_SECTION_WORDS \
                and share_found(prose, runs) < 0.3:
            reasons.append(f'the section "{heading[:60]}"')
    words = set(re.findall(r"\w+", new.lower()))
    gone = 0
    for table in _tables(old):
        cells = set(re.findall(r"\w{2,}", table.lower()))
        gone += bool(cells) and len(cells & words) < 0.6 * len(cells)
    if gone:
        reasons.append(f"{gone} table(s)")
    main = _main_text(old)
    share = share_found(main, runs)
    if share < 0.5 and len(main.split()) >= _MIN_SECTION_WORDS:   # less proves nothing
        reasons.append(f"{1 - share:.0%} of the old text")
    return reasons


def keeps_content(old, new, name, log, more=None):
    """True if `new` may replace `old`, the text of note `name`. Otherwise says
    why in the log, and the name is added to LEFT_ALONE.

    Two questions. Is there anything in the note that its sources do not account
    for? That is taken to be the user's, however short it is. A text that is
    exactly as this pipeline wrote it (safe_write.remember) has nothing of the
    kind; otherwise every piece of it must be in `new`, in the XML that `new` was
    made from, or in what `more` returns (more() -> a text or None; only called
    when it is needed). And would the new version lack something of the paper?"""
    reasons = []
    if not is_unedited(old):
        foreign = unaccounted(old, new, getattr(new, "source", ""))
        if foreign and more:
            foreign = unaccounted(old, new, getattr(new, "source", ""), more() or "")
        if foreign:
            reasons.append(f"it has text that is not in the source ({len(foreign)} place(s), first: "
                           f"\"{foreign[0][:80]}\"), which may be yours")
    lost = would_lose(old, new)
    if lost:
        reasons.append(f"the new version lacks {', '.join(lost)}")
    if reasons:
        LEFT_ALONE.append(name)
        log(f"  KEPT the text of {name}: {'; '.join(reasons)}.")
    return not reasons


LEFT_ALONE = []   # names of the notes that keeps_content() refused in this run


def report_left_alone(log):
    """The list at the end of a run."""
    names = list(dict.fromkeys(LEFT_ALONE))
    if names:
        log(f"Left alone, {len(names)} note(s): {', '.join(names)}. Reasons are above (KEPT). Move what is "
            f"yours to a separate file; if nothing is, run: refetch-fulltext.py --unedited FILE")


# ── Whose words are these? ────────────────────────────────────────────────────

# Written by the converter, never by a source.
_GENERATED = re.compile(r"^#{1,6} (?:Abstract|Main text|Figures and tables)$")
# These lines name parts of the paper. They count as the converter's only in its
# exact words and if every name is in the source: the rest is a remark.
_LEFT_OUT = re.compile(r"^\[(?:Left out from the end of the paper: (?P<titles>.+)\.|(?P<name>.+?) left out: (?:"
                       r"its layout does not convert to plain text|it is an image in the source|"
                       r"it cannot be written in one line|[\d,]+ words)\. See the original paper\.)\]$")
# What people write in a note and a paper does not contain.
_MARKUP = re.compile(r"\[\[|\]\]|==|~~|%%|`|\]\(|<!--|^\s*>|^\s*(?:[-*+]|\d+\.)\s+\[.?\]|(?:^|\s)#[^\W\d]|\*\*|\*\S|(?:^|\s)_\S")
# Brackets and marks that one version of the converter writes and another does not.
_CONVERTER_MARKS = re.compile(r"[\s\u200b\u2060\ufeff\u00ad\[\]^_(){}|*\\]+")
_SAME = str.maketrans("\u2018\u2019\u201c\u201d\u2010\u2011\u2012\u2013\u2014\u2212", "''\"\"------")
_PIECE, _NEAR = 12, 5000


def _bare(text):
    return _CONVERTER_MARKS.sub("", text.translate(_SAME))


def _exact(line):
    return "".join(line.split())


def unaccounted(old, *sources):
    """The lines of `old` that hold anything that is in none of the `sources`.

    A line counts as found if a source has it, or if it consists of pieces of 12
    characters or more that follow each other in a source: a converter may leave
    something out in the middle of a paragraph, but only a person adds to it. A
    short line or table cell must be a whole line of a source, because a few
    letters are found by chance."""
    lines = {line for s in sources for line in s.splitlines()}
    exact = {_exact(line) for line in lines}
    short = {_bare(line) for line in lines if len(line) <= 400}
    whole = [_bare(s) for s in sources if s]
    squeezed = _exact(" ".join(sources))

    def found(piece):
        bare = _bare(piece)
        if not bare:
            return not re.search(r"\S", piece) or _exact(piece) in exact
        return bare in short or len(bare) >= 20 and any(bare in w or _in_pieces(bare, w) for w in whole)

    def in_source(name):
        plain = re.sub(r"^(?:\d+(?:\.\d+)*|[A-Z])[.)]? ", "", name)   # without a section number
        return plain in ("Table", "equation", "Acknowledgements") \
            or any(found(n + end) for n in (name, plain) for end in ("", ".", ":"))

    def left_out_line(text):
        m = _LEFT_OUT.match(text)
        return bool(m) and all(map(in_source, m["titles"].split("; ") if m["titles"] else [m["name"]]))

    foreign, before, text = [], "", ""
    for line in old.splitlines():
        before, text = text, line.strip()   # a paragraph can run over several lines
        if not text or _exact(line) in exact or _GENERATED.match(text) or left_out_line(text) or re.fullmatch(r"\|(?: ?:?-+:? ?\|)+", text):
            continue
        # A bold label at the start, a heading and a list mark are the converter's.
        text = re.sub(r"^\*\*([^*]+)\*\*", r"\1", re.sub(r"^#+ ", "", text))
        # "**P < 0.01" can be the paper's; "**important**" is not.
        if any(_exact(text[m.start():])[:8] not in squeezed for m in _MARKUP.finditer(text)):
            foreign.append(line.strip())
            continue
        text = re.sub(r"^(?:- |\d+\. )", "", text)
        cells = [c.replace("\\|", "|") for c in re.split(r"(?<!\\)\|", text.strip("|"))] if text.startswith("|") else [text]
        if not all(found(c) for c in cells) and not (before and len(cells) == 1 and found(f"{before} {text}")):
            foreign.append(line.strip())
    return foreign


def _in_pieces(text, source):
    """Whether `text` is made of long pieces of `source`, in the same order."""
    at = i = 0
    while i < len(text):
        size = min(_PIECE, len(text) - i)
        start = source.find(text[i:i + size], at, at + _NEAR if i else len(source))
        if start < 0 or size < _PIECE and start != at:
            return False
        low, high = size, len(text) - i
        while low < high:       # the longest piece that starts here
            mid = (low + high + 1) // 2
            if source.startswith(text[i:i + mid], start):
                low = mid
            else:
                high = mid - 1
        i, at = i + low, start + low
    return True
