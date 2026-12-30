"""Replacing a paper's text never loses what the user wrote in it: the old file
is saved outside the vault first, and without that copy nothing is replaced."""
import importlib.util
import os
import stat
import sys
import unittest
from unittest import mock

from sandbox import SCRIPTS, SandboxCase

NEW = "\n\n".join(f"## Section {i}\n\n" + "Full text of the paper. " * 100 for i in range(4))


class ReplacedNotes(SandboxCase):
    def setUp(self):
        super().setUp()
        self.saved = self.nav / "replaced-notes"

    def paper(self, name="Paper.md", **fields):
        return self.unedited(self.note(name, "\nThe abstract.\n\n## Old part\n\nAn older sentence.", **fields))

    def check(self, run, *notes):
        """`run` replaces the text of `notes`. Returns nothing; asserts that it
        does so only with a copy, and without overwriting an earlier copy."""
        before = self.snapshot()
        self.saved.write_text("a file where the folder should be")
        out = run()
        self.assertEqual(self.snapshot(), before, "replaced without a copy")
        self.assertEqual(out.count("could be saved, so its text was not replaced"), len(notes), out)
        self.saved.unlink()

        self.saved.mkdir()
        for note in notes:
            (self.saved / note.name).write_text("an earlier copy")
        out = run()
        for note in notes:
            self.assertIn("Full text of the paper.", note.read_text())
            self.assertNotIn("An older sentence.", note.read_text())
            copy = self.saved / f"{note.stem}-2.md"
            self.assertEqual(copy.read_bytes(), before[note.name])
            self.assertEqual((self.saved / note.name).read_text(), "an earlier copy")
            self.assertIn(f"saved to {copy}", out)

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "needs PyYAML")
    def test_upgrade_stubs(self):
        notes = [self.paper("Abstract.md", pmid=1, enrichment_status="abstract-only", full_text="false"),
                 self.paper("Pdf.md", pmid=2, pmcid="PMC2", enrichment_status="pubmed", full_text="true"),
                 self.paper("Html.md", pmid=3, enrichment_status="publisher-html", full_text="true")]
        self.check(lambda: self.run_inside(
            "upgrade-stubs.py", "--all", RATE_LIMIT_DELAY=0, fetch_pmc_text=lambda pmcid: NEW,
            fetch_best_jats=lambda pmid, known_pmcid=None: (NEW, "pmcid", f"PMC{pmid}"))[0], *notes)

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "needs PyYAML")
    def test_upgrade_preprints(self):
        note = self.paper(pmid=1, title="A paper", authors="[Jane Smith]", status="preprint",
                          enrichment_status="biorxiv", full_text="true")
        published = {"pmid": "1", "pmcid": "PMC1", "journal": "J Test", "doi": "10.1000/a", "year": 2024}
        self.check(lambda: self.run_inside(
            "upgrade-preprints.py", "--all", RATE_LIMIT_DELAY=0, fetch_pmc_text=lambda pmcid: NEW,
            fetch_pubmed_by_pmid=lambda pmid: dict(published))[0], note)

    def test_add_paper_biorxiv_stub(self):
        doi = "10.1101/2024.01.01.123456"
        note = self.paper(doi=doi, status="preprint", enrichment_status="abstract-only", full_text="false")
        self.check(lambda: self.run_inside(
            "add-paper.py", "--biorxiv", doi, fetch_biorxiv_metadata=lambda *a: {"doi": doi},
            fetch_biorxiv_jats=lambda art: NEW)[0], note)

    def test_add_paper_html(self):
        note = self.paper(doi="10.1000/a", enrichment_status="abstract-only", full_text="false")
        self.check(lambda: self.run_inside(
            "add-paper.py", "--html", "https://example.org/a", "--doi", "10.1000/a",
            _curl_get_html=lambda *a, **k: "<html></html>",
            extract_publisher_html=lambda *a, **k: NEW)[0], note)

    def convert(self):
        r = self.run_script(SCRIPTS / "convert-vault.py")
        return r.stdout + r.stderr   # exit 1 when nothing could be saved

    def pdf(self, name, doi=""):
        (self.root / "sources" / name).touch()
        (self.root / "pdf.txt").write_text(f"{doi}\n{NEW}\n")
        self.executable(self.bin / "pdftotext", f"#!/bin/sh\ncat {self.root}/pdf.txt\n")
        self.executable(self.bin / "docling", "#!/bin/sh\nexit 1\n")

    def test_convert_vault_fills_a_stub_found_by_doi(self):
        note = self.paper(doi="10.1000/a", title="A paper that is found by its DOI", enrichment_status="abstract-only",
                          full_text="false")
        self.pdf("download.pdf", "A paper that is found by its DOI\ndoi 10.1000/a")
        self.check(self.convert, note)

    def test_convert_vault_overwrites_a_stub_with_the_pdfs_name(self):
        note = self.paper(full_text="false")
        self.pdf("Paper.pdf")
        self.check(self.convert, note)

    @unittest.skipUnless(importlib.util.find_spec("bs4"), "needs beautifulsoup4")
    def test_extract_mhtml(self):
        note = self.paper(enrichment_status="abstract-only", full_text="false")
        self.check(lambda: self.run_inside("extract-mhtml.py", "page.mhtml", "--into", note,
                                           extract=lambda path: NEW)[0], note)

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "needs PyYAML")
    def test_a_metadata_change_alone_saves_no_copy(self):
        note = self.paper(pmid=1, title="A paper", authors="[Jane Smith]", status="preprint",
                          enrichment_status="biorxiv", full_text="true")
        self.run_inside("upgrade-preprints.py", "--all", RATE_LIMIT_DELAY=0,
                        fetch_pubmed_by_pmid=lambda pmid: {"pmid": "1", "journal": "J Test"})
        self.assertIn("journal: J Test", note.read_text())
        self.assertIn("An older sentence.", note.read_text())
        self.assertFalse(self.saved.exists())


class SafeWrite(SandboxCase):
    def test_the_file_keeps_its_nature(self):
        with mock.patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
            import safe_write
        real = self.vault / "Real.md"
        real.write_text("old")
        real.chmod(0o640)
        link = self.vault / "Link.md"
        link.symlink_to(real.name)
        with safe_write.replacing(link) as f:
            temporary = {p.name for p in self.vault.iterdir()} - {"Real.md", "Link.md"}
            f.write(b"new")
        self.assertEqual(len(temporary), 1)
        for name in temporary:   # no scan for *.md or for visible files may see it
            self.assertTrue(name.startswith(".") and not name.endswith(".md"), name)
        self.assertTrue(link.is_symlink())
        self.assertEqual(real.read_text(), "new")
        self.assertEqual(stat.S_IMODE(real.stat().st_mode), 0o640)
        self.assertEqual(len(list(self.vault.iterdir())), 2)
        if os.geteuid() != 0:   # root can write anything
            real.chmod(0o444)
            with self.assertRaises(OSError):
                safe_write.write_text(real, "newer")
            self.assertEqual(real.read_text(), "new")


if __name__ == "__main__":
    unittest.main()
