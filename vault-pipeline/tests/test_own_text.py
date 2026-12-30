"""Nothing the user wrote in a note is ever replaced, however short it is."""
import importlib.util
import unittest

from sandbox import SCRIPTS, SandboxCase


def prose(seed, words=200):
    return " ".join(f"{seed}word{i}" for i in range(words))


ABSTRACT = "BACKGROUND: " + prose("abstract", 60)
RESULT = f"In 10<sup>-3</sup> M<xref ref-type=\"bibr\">7</xref> we found this. {prose('result', 300)}"
XML = (f"<article><front><article-meta><abstract><p>{prose('abstract', 60)}</p></abstract></article-meta></front>"
       f"<body><p>{prose('intro')}</p><sec><title>Results</title><p>{RESULT}</p></sec></body></article>")
PUBMED = (f"<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>1</PMID><Article><Abstract><AbstractText Label=\"BACKGROUND\">"
          f"{prose('abstract', 60)}</AbstractText></Abstract></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>")
# As an earlier converter wrote it, before there was a list of unedited texts.
PAPER = f"\n## Abstract\n\n{prose('abstract', 60)}\n\n## Results\n\nIn 10-3 M7 we found this. {prose('result', 300)}"
STUB = f"\n## Abstract\n\n{ABSTRACT}"
REMARKS = {
    "a short line": lambda t: t + "\n\nCite in aim 2!",
    "a callout": lambda t: t + "\n\n> [!note] weak n=3 here",
    "a link": lambda t: t + "\n\n[[Smith 2021]]",
    "a task": lambda t: t + "\n\n- [ ] repeat the dose",
    "a tag": lambda t: t + "\n\n#check",
    "a question mark": lambda t: t.replace("word50 ", "word50 (?) ", 1),
    "a highlight": lambda t: t.replace("abstractword50", "==abstractword50=="),
    "bold": lambda t: t.replace("abstractword50", "**abstractword50**"),
    "one word in a sentence": lambda t: t.replace("abstractword50 ", "abstractword50 not ", 1),
    "a sentence in a paragraph": lambda t: t.replace("abstractword50 ", "abstractword50 I doubt this. ", 1),
    "another number": lambda t: t.replace("abstractword50 ", "abstractword51 ", 1),
    "a line of a table": lambda t: t + "\n\n| dose | mine |\n| --- | --- |\n| 5 | ok |",
}


@unittest.skipUnless(importlib.util.find_spec("yaml"), "needs PyYAML")
class OwnText(SandboxCase):
    def setUp(self):
        super().setUp()
        self.known = self.nav / "_pipeline-texts.txt"

    def note_with(self, body, status):
        return self.note("P.md", body, pmid=1, pmcid="PMC1", enrichment_status=status,
                         full_text="false" if status == "abstract-only" else "true")

    def refetch(self, *args):
        return self.run_inside("refetch-fulltext.py", "--again", *args, get=lambda url, params=None, *waits:
                               PUBMED if (params or {}).get("db") == "pubmed" else XML)

    def nightly(self):
        return self.run_inside("upgrade-stubs.py", "--all", RATE_LIMIT_DELAY=0, _http_get=lambda *a, **k: XML,
                               ncbi_get=lambda endpoint, params: PUBMED if params["db"] == "pubmed" else XML)

    def add_again(self):
        return self.run_inside("add-paper.py", "1", http_get_retry=lambda url, **k: PUBMED if "db=pubmed" in url else XML)

    def test_an_unedited_note_is_updated(self):
        for name, run, body, status in (("refetch", self.refetch, PAPER, "pmcid"), ("refetch a stub", self.refetch, STUB, "abstract-only"),
                                        ("nightly", self.nightly, STUB, "abstract-only"), ("add again", self.add_again, STUB, "abstract-only")):
            with self.subTest(name):
                note = self.note_with(body, status)
                out, code = run()
                self.assertEqual(code, 0, out)
                self.assertIn("introword5 ", note.read_text(), out)
                self.assertIn("In 10^-3 M[7] we found", note.read_text())

    def test_any_remark_keeps_the_note_as_it_is_and_lists_it(self):
        for name, run, body, status in (("refetch", self.refetch, PAPER, "pmcid"), ("nightly", self.nightly, STUB, "abstract-only"),
                                        ("add again", self.add_again, STUB, "abstract-only")):
            for remark, write in REMARKS.items():
                for listed in (False, True):   # was the note on the list before the remark was written?
                    with self.subTest(name, remark=remark, listed=listed):
                        self.known.unlink(missing_ok=True)
                        if listed:
                            self.unedited(self.note_with(body, status))
                        self.assertNotEqual(write(body), body)
                        note = self.note_with(write(body), status)
                        before = note.read_bytes()
                        out, code = run()
                        self.assertEqual((note.read_bytes(), code), (before, 0), out)
                        self.assertIn("KEPT the text of P.md", out)

    def test_a_pdf_or_publisher_text_is_replaced_only_if_it_is_known_to_be_unedited(self):
        body = f"\n## Results\n\n{prose('result', 300)} Printed on page 7."
        for status in ("pubmed", "publisher-html"):
            with self.subTest(status):
                self.known.unlink(missing_ok=True)
                note = self.note_with(body, status)
                before = note.read_bytes()
                out, _ = self.nightly()
                self.assertEqual(note.read_bytes(), before)
                self.assertIn("Left alone, 1 note(s): P.md", out)
                out, code = self.refetch("--unedited", str(note))   # the user says so
                self.assertEqual((note.read_bytes(), code), (before, 0), out)
                self.nightly()
                self.assertIn("introword5 ", note.read_text())

    def test_new_notes_are_listed_and_a_remark_takes_them_off(self):
        self.executable(self.bin / "docling", "#!/bin/sh\nexit 1\n")
        self.executable(self.bin / "pdftotext", '#!/bin/sh\ncat "$1"\n')
        (self.root / "sources" / "P.pdf").write_text(f"A title\n{prose('result', 300)}\n")
        self.assertEqual(self.run_script(SCRIPTS / "convert-vault.py").returncode, 0)
        note = self.vault / "P.md"
        text = note.read_text().replace('pmid: ""', "pmid: 1\npmcid: PMC1\nenrichment_status: pubmed")
        for remark, replaced in (("", True), ("\nCite in aim 2!\n", False)):
            with self.subTest(remark):
                note.write_text(text + remark)
                out, _ = self.nightly()
                self.assertEqual("introword5 " in note.read_text(), replaced, out)

    def test_looking_for_notices_lists_unedited_abstracts(self):
        """So that the PDF of a paper added before the list existed can fill its note."""
        for body, listed in ((STUB, True), (STUB + "\n\nCite in aim 2!", False)):
            with self.subTest(listed):
                self.known.unlink(missing_ok=True)
                self.note_with(body, "abstract-only")
                self.refetch("--notices")
                self.assertEqual(self.known.exists(), listed)


if __name__ == "__main__":
    unittest.main()
