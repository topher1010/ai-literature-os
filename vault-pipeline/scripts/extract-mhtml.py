#!/usr/bin/env python3
"""
extract-mhtml.py: pull article full text out of a browser-saved .mhtml page.

For papers whose publisher blocks scripted access (Cloudflare 403s, or a
JavaScript-rendered page that returns only a small shell to curl) but which you
can read in your own browser: open the full-text HTML view, save it as
"Webpage, Complete" / "Single File" (.mhtml), and run this script on it.

MHTML is preferred over PDF for this: it is born-digital, so exact statistics,
plus-minus signs, Greek letters and true Unicode minus signs survive, where
PDF extraction often mangles them.

Two modes:

  extract-mhtml.py PAGE.mhtml > body.md
      Print the extracted markdown to stdout (character count on stderr).

  extract-mhtml.py PAGE.mhtml --into $VAULT_DIR/Author-2024-Title.md [--dry-run]
      Upgrade an existing vault note in place: replace its body with the
      extracted text, set full_text: true and enrichment_status: publisher-html,
      and keep every other frontmatter field. Refuses when the note already sits
      at or above the publisher-html tier (fulltext_tier.py: text only moves up
      the ladder), when the note has no frontmatter, or when the extraction is
      under --min-words. The nightly upgrade-stubs.py can still promote the note
      to PMC / Europe PMC JATS later.

Always check that the saved page is the paper the note describes (title words
against the PubMed record) before using --into: saved filenames are easy to
mislabel. After an upgrade, re-embed (qmd-openrouter.sh update && embed) and
re-run paperqa-index.py, or let the nightly sync do it.

Extraction notes (each of these was a real bug on some publisher):
  - Parse the MIME multipart with the email module and take the largest
    text/html part, decoded with get_payload(decode=True). get_content()
    mojibakes smart quotes and Greek letters.
  - Every chrome-dropping rule is size-guarded. Publisher class names embed
    words like "Share" or "Header" inside content-widget names, so a naive
    class regex can delete the whole article. Real chrome is small.
  - The paragraph-container fallback is decided by text volume, not tag count:
    some pages emit a few stray <p> tags while the prose sits in bare <div>s.
  - Hover-popup reference cards duplicate the bibliography inline; they are
    stripped.
  - Some publisher pages omit the abstract from the article body. The output
    starts at the Abstract heading when there is one.

Requires beautifulsoup4.
"""
import argparse
import email
import re
import sys
from email import policy
from pathlib import Path

from bs4 import BeautifulSoup

DROP_CLASS = re.compile(r'(nav|menu|banner|advert|related|recommend|access-option|paywall|toolbar|breadcrumb|cookie|footer|header|sidebar|social|share|metric|altmetric|citation-tool|figure-viewer|skip|search|login|subscribe|copyright-line|author-info-card)', re.I)
DROP_TAGS = ['script', 'style', 'noscript', 'nav', 'header', 'footer', 'aside', 'form', 'button', 'svg', 'iframe']
LINK_LABELS = re.compile(r'^\s*(Crossref|PubMed|Web of Science®?|Google Scholar|Go to Reference|View Article|CAS|Abstract\s*\|\s*Full Text|Full Text|PDF|Download|Cited By|Open in new tab|View in Article|Scholar)\s*$', re.I)

# Never decompose a block with more text than this when dropping "chrome".
CHROME_MAX = 1500


def html_from_mhtml(path):
    with open(path, 'rb') as f:
        msg = email.message_from_binary_file(f, policy=policy.default)
    best = b''
    for part in msg.walk():
        if part.get_content_type() == 'text/html':
            payload = part.get_payload(decode=True)   # NOT get_content()
            if payload and len(payload) > len(best):
                best = payload
    for enc in ('utf-8', 'latin-1'):
        try:
            return best.decode(enc)
        except UnicodeDecodeError:
            continue
    return best.decode('utf-8', 'replace')


def pick_container(soup):
    for sel in ['div.hlFld-Fulltext', 'div.pagefulltext', 'section#bodymatter', 'div#bodymatter',
                'div.article-body', 'div.article__body', 'div.c-article-body', 'main#main-content',
                'div#center-inner-article', 'article', 'main', 'div[role=main]']:
        el = soup.select_one(sel)
        if el and len(el.get_text(' ', strip=True)) > 3000:
            return el
    cands = soup.find_all(['article', 'main', 'div', 'section'])
    return max(cands, key=lambda e: len(e.get_text(' ', strip=True)), default=soup)


def extract(path):
    soup = BeautifulSoup(html_from_mhtml(path), 'html.parser')
    for t in soup(DROP_TAGS):
        t.decompose()
    # Chrome is small. Never decompose a large block: publisher class names embed
    # words like 'Share'/'Header' inside content-widget names, which would nuke
    # the article.
    for el in list(soup.find_all(attrs={'class': True})):
        if el.decomposed or el.parent is None:
            continue
        cls = el.get('class') or []
        if isinstance(cls, str):
            cls = [cls]
        if DROP_CLASS.search(' '.join(cls)) and len(el.get_text(' ', strip=True)) <= CHROME_MAX:
            el.decompose()
    for el in list(soup.find_all(attrs={'id': True})):
        if el.decomposed or el.parent is None:
            continue
        if DROP_CLASS.search(el.get('id') or '') and len(el.get_text(' ', strip=True)) <= CHROME_MAX:
            el.decompose()
    node = pick_container(soup)
    # Publisher noise: hover-popup reference cards duplicate the whole
    # bibliography inline. Keep the wrapper so inline citation numbers survive.
    for sel in ['.dropBlock__holder', '.dropBlock__body', '.dropBlock__body__outer',
                '.citation-content', '.citation']:
        for el in list(node.select(sel)):
            if not el.decomposed and el.parent is not None:
                el.decompose()
    BLOCK = ['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'li', 'td', 'th', 'figcaption', 'blockquote']
    targets = node.find_all(BLOCK)
    # Decide by TEXT VOLUME, not tag count: some publishers emit a handful of
    # stray <p> tags while the real prose sits in bare <div>s.
    total_len = len(node.get_text(' ', strip=True)) or 1
    p_len = sum(len(t.get_text(' ', strip=True)) for t in targets if t.name == 'p')
    if p_len / total_len < 0.30:
        # This publisher wraps paragraphs in bare <div>; take leaf-block divs/sections.
        targets = []
        for el in node.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'div', 'section',
                                 'li', 'td', 'th', 'figcaption']):
            if el.name in ('div', 'section', 'li', 'td', 'th', 'figcaption'):
                if el.find(['div', 'section', 'p']):   # not a leaf block
                    continue
            targets.append(el)
    out = []
    for el in targets:
        txt = re.sub(r'\s+', ' ', el.get_text(' ', strip=True)).strip()
        if not txt or LINK_LABELS.match(txt):
            continue
        if el.name.startswith('h'):
            out.append(f"\n{'#' * min(int(el.name[1]) + 1, 6)} {txt}")
        else:
            out.append(txt)
    # Dedupe consecutive repeats.
    ded = []
    for line in out:
        if not ded or line != ded[-1]:
            ded.append(line)
    text = '\n\n'.join(ded)
    text = re.sub(r'\n{3,}', '\n\n', text)
    # Start at the Abstract if present.
    m = re.search(r'\n#+ *(Abstract|ABSTRACT|Summary)\b', text)
    if m:
        text = text[m.start():]
    return text.strip()


def _set_fm_field(fm_inner, key, value):
    """Set `key: value` in a frontmatter block (no --- fences); replace or append."""
    pat = re.compile(rf'(?m)^{re.escape(key)}:\s*.*$')
    line = f"{key}: {value}"
    if pat.search(fm_inner):
        return pat.sub(line, fm_inner, count=1)
    return fm_inner.rstrip("\n") + "\n" + line


def _fm_value(fm_inner, key):
    m = re.search(rf'(?m)^{re.escape(key)}:\s*(.*)$', fm_inner)
    return m.group(1).strip().strip('"').strip("'") if m else None


def upgrade_note(note, body, min_words, dry_run=False):
    """Write `body` into vault note `note` as publisher-html. Returns exit code."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fulltext_tier import fulltext_tier
    from safe_write import NoteNotWritten, replace_body
    from text_compare import keeps_content, report_left_alone

    text = note.read_text(encoding="utf-8")
    m = re.match(r'^---\n(.*?)\n---\n?(.*)$', text, re.DOTALL)
    if not m:
        print(f"REFUSED: {note.name} has no frontmatter", file=sys.stderr)
        return 1
    fm_inner = m.group(1)
    current = {"enrichment_status": _fm_value(fm_inner, "enrichment_status"),
               "full_text": _fm_value(fm_inner, "full_text")}
    old_tier = fulltext_tier(current)
    new_tier = fulltext_tier({"enrichment_status": "publisher-html", "full_text": True})
    if old_tier >= new_tier:
        print(f"REFUSED: {note.name} is already at tier {old_tier} "
              f"({current['enrichment_status']}); publisher-html is tier {new_tier}. "
              f"Full text only moves up the ladder.", file=sys.stderr)
        return 1
    words = len(body.split())
    if words < min_words:
        print(f"REFUSED: extraction is only {words} words (need >= {min_words}); "
              f"check the saved page is the full-text view", file=sys.stderr)
        return 1
    say = lambda line: print(line.strip(), file=sys.stderr)  # noqa: E731
    if not keeps_content(m.group(2), body, note.name, log=say):
        report_left_alone(say)
        return 1
    if dry_run:
        print(f"[DRY RUN] Would upgrade {note.name}: tier {old_tier} -> {new_tier}, "
              f"{words} words", file=sys.stderr)
        return 0
    new_inner = _set_fm_field(fm_inner, "full_text", "true")
    new_inner = _set_fm_field(new_inner, "enrichment_status", "publisher-html")
    try:
        replace_body(note, "---\n" + new_inner + "\n---\n\n" + body.strip() + "\n",
                     log=lambda line: print(line.strip(), file=sys.stderr))
    except NoteNotWritten as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"Upgraded {note.name} -> publisher-html ({words} words)", file=sys.stderr)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mhtml", help="browser-saved .mhtml file")
    ap.add_argument("--into", metavar="NOTE.md", type=Path,
                    help="upgrade this vault note in place instead of printing")
    ap.add_argument("--min-words", type=int, default=1000,
                    help="refuse --into below this many words (default 1000)")
    ap.add_argument("--dry-run", action="store_true", help="with --into: report only")
    args = ap.parse_args()

    body = extract(args.mhtml)
    print(f"[{len(body)} chars, {len(body.split())} words]", file=sys.stderr)
    if args.into is None:
        sys.stdout.write(body)
        return 0
    if not args.into.exists():
        print(f"ERROR: {args.into} not found", file=sys.stderr)
        return 1
    return upgrade_note(args.into, body, args.min_words, dry_run=args.dry_run)


if __name__ == '__main__':
    sys.exit(main())
