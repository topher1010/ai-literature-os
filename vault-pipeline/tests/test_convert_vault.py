"""A PDF is matched to a paper only when it is that paper, and no file in the
source folder is passed over without a word. The PDF programs are stand-ins: a
"PDF" here is a text file with its text in it."""
import json
import unittest

from sandbox import SCRIPTS, SandboxCase

TITLE = "Leptin lowers food intake in a mouse model that this test made up"
AUTHORS = ["Jane Smith", "Ana Muñoz", "Bo Lindgren", "Chris Tanaka"]
ABSTRACT = " ".join(f"abstractword{i}" for i in range(80))
BODY = " ".join(f"bodyword{i}" for i in range(600))
ARTICLE = f"{TITLE}\n{', '.join(AUTHORS)}\ndoi 10.1000/a\n{ABSTRACT}\n{BODY}\n"
# Prints the article's reference in full on its first page, DOI first.
COMMENTARY = (f"doi 10.1000/a\nComment on: {', '.join(AUTHORS)}. {TITLE}. J Test 2024.\nA different view\nEva Novak\n"
              + " ".join(f"commentword{i}" for i in range(500)))


class ConvertVault(SandboxCase):
    def setUp(self):
        super().setUp()
        self.executable(self.bin / "pdftotext", '#!/bin/sh\nfor f; do [ -f "$f" ] && cat "$f"; done; exit 0\n')
        self.executable(self.bin / "docling", "#!/bin/sh\nexit 1\n")
        self.sources = self.root / "sources"

    def paper(self, body=ABSTRACT, **fields):
        return self.note("Paper.md", f"\n## Abstract\n\n{body}", **{
            "pmid": 1, "title": f'"{TITLE}"', "authors": f"[{', '.join(AUTHORS)}]", "doi": "10.1000/a",
            "full_text": "false", "enrichment_status": "abstract-only", **fields})

    def convert(self, code=0, **pdfs):
        for name, text in pdfs.items():
            path = self.sources / name.replace("__", "/").replace("_PDF", ".PDF").replace("_pdf", ".pdf")
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
        r = self.run_script(SCRIPTS / "convert-vault.py")
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r.stdout

    def names(self):
        return sorted(p.name for p in self.vault.iterdir())

    # ── whose PDF is it? ────────────────────────────────────────────────────

    def test_the_papers_own_pdf_fills_it(self):
        note = self.paper()
        self.convert(own_pdf=ARTICLE)
        self.assertEqual(self.names(), ["Paper.md"])
        self.assertIn("bodyword5 ", note.read_text())
        self.assertIn("\nfull_text: true\n", note.read_text())

    def test_a_commentary_that_prints_the_articles_doi_stays_separate(self):
        for full in (False, True):
            with self.subTest(article_has_full_text=full):
                note = self.paper(**({"body": f"{ABSTRACT}\n\n## Results\n\n{BODY}", "full_text": "true",
                                      "enrichment_status": "pmcid"} if full else {}))
                before = note.read_bytes()
                out = self.convert(comment_pdf=COMMENTARY)
                self.assertEqual(note.read_bytes(), before)
                self.assertEqual(self.names(), ["Paper.md", "comment.md"])
                self.assertIn("WARNING: comment.pdf prints DOI 10.1000/a (Paper.md), but its text does not match", out)
                self.assertIn('doi: ""', (self.vault / "comment.md").read_text())   # not the article's DOI
                (self.vault / "comment.md").unlink()
                (self.nav / "_manifest.json").unlink()

    def test_a_paper_that_only_cites_the_doi_stays_separate(self):
        note = self.paper()
        before = note.read_bytes()
        out = self.convert(other_pdf=f"Another paper\nEva Novak\nsee 10.1000/a\n{BODY}")
        self.assertEqual(note.read_bytes(), before)
        self.assertIn("neither the title nor the authors", out)

    def test_a_pdf_skipped_on_its_doi_alone_is_looked_at_again(self):
        """Before titles were compared, a commentary was skipped for good."""
        self.paper(body=f"{ABSTRACT}\n\n## Results\n\n{BODY}", full_text="true", enrichment_status="pmcid")
        manifest = self.nav / "_manifest.json"
        manifest.write_text(json.dumps({n: {"skip": True, "duplicate_of": "DOI:10.1000/a"}
                                        for n in ("comment.pdf", "own.pdf")}))
        self.convert(comment_pdf=COMMENTARY, own_pdf=ARTICLE)
        self.assertEqual(self.names(), ["Paper.md", "comment.md"])
        self.assertTrue(json.loads(manifest.read_text())["own.pdf"]["confirmed"])

    def test_full_text_without_a_label_is_not_replaced(self):
        long = " ".join(f"myword{i}" for i in range(1200))
        note = self.paper(body=f"{ABSTRACT}\n\n## Results\n\n{long}", enrichment_status="pubmed")
        note.write_text(note.read_text().replace("full_text: false\n", ""))
        before = note.read_bytes()
        self.convert(own_pdf=ARTICLE)
        self.assertEqual(note.read_bytes(), before)
        self.assertEqual(self.names(), ["Paper.md"])

    def test_a_doi_found_earlier_is_used_again(self):
        """It may sit on a later page than a new search looks at."""
        note = self.paper()
        (self.nav / "_manifest.json").write_text(json.dumps(
            {"own.pdf": {"skip": True, "duplicate_of": "DOI:10.1000/a"}}))
        self.convert(own_pdf=ARTICLE.replace("doi 10.1000/a\n", "") + "\f\f\fdoi 10.1000/a")
        self.assertEqual(self.names(), ["Paper.md"])
        self.assertIn("bodyword5 ", note.read_text())

    # ── nothing is passed over quietly ──────────────────────────────────────

    def test_files_with_the_same_name_in_different_folders(self):
        self.convert(a__smith_pdf=f"One\n{BODY}", b__smith_pdf=f"Two\n{ABSTRACT} {ABSTRACT} {BODY}",
                     c__smith_pdf=f"One\n{BODY}")
        self.assertEqual(self.names(), ["smith-2.md", "smith.md"])
        out = self.convert()   # and the second run leaves both alone
        self.assertEqual(self.names(), ["smith-2.md", "smith.md"])
        self.assertIn("identical to a/smith.pdf", out)

    def test_pdf_suffix_in_capitals(self):
        self.convert(SCAN_PDF=f"One\n{BODY}")
        self.assertEqual(self.names(), ["SCAN.md"])

    def test_what_a_failed_conversion_leaves_is_not_the_next_papers_text(self):
        self.executable(self.bin / "docling", (
            "#!/bin/sh\nout=$2; for f; do last=$f; done\n"
            'case $last in *first.pdf) echo "Text of the first" > "$out/a.md"; exit 1;; esac\n'
            f'echo "Text of the second {BODY}" > "$out/b.md"\n'))
        self.convert(first_pdf=f"One\n{BODY}", second_pdf=f"Two\n{BODY}")
        self.assertEqual(self.names(), ["first.md", "second.md"])
        self.assertIn("Text of the second", (self.vault / "second.md").read_text())

    def test_a_pdf_with_almost_no_text_never_fills_a_paper(self):
        """A scan (Docling: empty file, exit code 0) and a short supplement."""
        first_page = f"{TITLE}\n{', '.join(AUTHORS)}\ndoi 10.1000/a\n{ABSTRACT}\n"
        for docling_says, pdf in (("", ""), ("", first_page), ("Table S1. Six words of text.", first_page)):
            for name in ("scan_pdf", "Paper_pdf"):   # found by its DOI, or by the note's name
                with self.subTest(docling_says, pdf=bool(pdf), name=name):
                    self.executable(self.bin / "docling", f'#!/bin/sh\nprintf "%s" "{docling_says}" > "$2/x.md"\n')
                    note = self.paper(body="A short abstract.", title='""', authors="[]") if not pdf else self.paper()
                    before = note.read_bytes()
                    out = self.convert(code=1, **{name: pdf})
                    self.assertEqual(note.read_bytes(), before, out)
                    self.assertEqual(self.names(), ["Paper.md"])
                    self.assertIn("ERROR", out)
                    if docling_says:   # it is not converted again every night
                        self.assertIn("still has too little text", self.convert())
                    (self.nav / "_manifest.json").unlink()
                    for p in self.sources.iterdir():
                        p.unlink()

    def test_a_file_that_cannot_be_converted_gives_an_error(self):
        out = self.convert(code=1, empty_pdf="", good_pdf=f"One\n{BODY}")
        self.assertIn("ERROR: could not convert empty.pdf", out)
        self.assertEqual(self.names(), ["good.md"])


if __name__ == "__main__":
    unittest.main()
