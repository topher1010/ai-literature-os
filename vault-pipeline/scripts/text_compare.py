"""
text_compare.py: what would be lost if a paper's text were replaced?

A better source is not always a better text: PMC versions can lack a table, and
a user may have written in the note. Every script that replaces a body asks
would_lose() first and keeps the old text when something of substance is missing.

Texts are compared as runs of 12 letters and digits with everything else taken
out, so spacing, line breaks, hyphenation and markup do not matter. Measured on
the same 135 open-access papers converted by two versions of the converter, 37 of
6,065 paragraphs were under 70% found again, all of them equations.
"""

import re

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


def keeps_content(old, new, name, log):
    """True if `new` may replace `old`. Otherwise says why in the log."""
    lost = would_lose(old, new)
    if lost:
        log(f"  WARNING: {name} not upgraded. The new version lacks {', '.join(lost)}, so the old text stays. "
            f"If the missing part is your own, move it to a separate file.")
    return not lost


def not_in(old, new):
    """Paragraphs of `old` that are not in `new`. For a new download of the same
    source these are the user's own words. Equations are written differently
    from one converter to the next, so a paragraph that is mostly symbols does
    not count."""
    runs, found = text_runs(new), []
    for part in re.split(r"\n\s*\n", old):
        words = part.split()
        if len(_squash(part)) >= 20 and "\\begin{" not in part \
                and sum(len(w.strip(".,;()")) > 2 for w in words) >= 0.4 * len(words) \
                and share_found(part, runs) < 0.5:
            found.append(" ".join(words))
    return found
