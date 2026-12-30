"""Long headers are read to the end, and related_papers entries stay valid."""
import unittest

from sandbox import SCRIPTS, SandboxCase

try:
    import yaml
except ImportError:
    yaml = None

LONG = "\n" + "\n".join(f"  - Finding {i} takes up some space in this header." for i in range(150))
FULL = "\n\n".join(f"## Section {i}\n\n" + "Full text of the paper. " * 100 for i in range(4))


class LongHeaders(SandboxCase):
    def test_convert_vault_sees_a_paper_with_a_long_header(self):
        self.executable(self.bin / "pdftotext", f"#!/bin/sh\ncat {self.root}/pdf.txt\n")
        self.executable(self.bin / "docling", "#!/bin/sh\nexit 1\n")
        (self.root / "pdf.txt").write_text(f"A paper with a very long header\ndoi 10.1000/a\nThe old text.\n{FULL}\n")
        (self.root / "sources" / "download.pdf").touch()
        for status, full_text, filled in (("pmcid", "true", False), ("abstract-only", "false", True)):
            with self.subTest(status):
                (self.nav / "_manifest.json").unlink(missing_ok=True)
                note = self.note("Paper.md", "The old text.", key_findings=LONG, title="A paper with a very long header", doi="10.1000/a",
                                 full_text=full_text, enrichment_status=status)
                self.assertGreater(note.stat().st_size, 4096)
                r = self.run_script(SCRIPTS / "convert-vault.py")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(list(self.snapshot()), ["Paper.md"], "the PDF became a second file")
                self.assertEqual("Full text of the paper." in note.read_text(), filled)

    def test_add_paper_upgrades_a_preprint_with_a_long_header(self):
        doi = "10.1101/2024.01.01.123456"
        note = self.note("Paper.md", "The abstract.", key_findings=LONG, doi=doi, status="preprint",
                         full_text="false", enrichment_status="abstract-only")
        self.unedited(note)
        out, code = self.run_inside("add-paper.py", "--biorxiv", doi, fetch_biorxiv_jats=lambda art: FULL,
                                    fetch_biorxiv_metadata=lambda *a: {"doi": doi})
        self.assertEqual(code, 0, out)
        self.assertIn("Full text of the paper.", note.read_text())


@unittest.skipUnless(yaml, "needs PyYAML")
class RelatedPapers(SandboxCase):
    def test_entries_survive_repeated_rewrites(self):
        entries = ["[[Smith 2021]]", "Lee 2020: contradicts this", "@smith2021", "[1] Lee", "#check this",
                   'She said "no"', "Smith_2021.md"]
        forms = {
            "list": ("\n" + "\n".join("  - '" + e + "'" for e in entries), entries),
            "single value": ('"[[Smith 2021]]"', "[[Smith 2021]]"),
        }
        for form, (written, expected) in forms.items():
            with self.subTest(form):
                note = self.note("Paper.md", title="A paper that this test made up entirely",
                                 authors="[Jane Smith]", year=2021, related_papers=written)
                for _ in range(3):   # no PubMed match, so the header is rewritten each time
                    self.run_inside("enrich-paper.py", "--all", search_pmids=lambda query: [])
                    head = note.read_text().split("---\n")[1]
                    self.assertEqual(yaml.safe_load(head)["related_papers"], expected)
                self.assertIn("enrichment_status: failed", head)
                if form == "list":   # simple entries are written as before
                    self.assertIn("\n  - Smith_2021.md\n", head)


if __name__ == "__main__":
    unittest.main()
