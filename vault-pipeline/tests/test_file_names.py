"""add-paper.py never writes a new paper over an existing file, even when
several papers get the same generated name."""
import unittest

from sandbox import SandboxCase

SAME = {"title": "The same first six title words and more", "authors": ["Jane Smith"], "year": 2024,
        "journal": "J Test", "abstract": "An abstract."}
NAME = "Smith-2024-same_first_six_title_words_more"


class FileNames(SandboxCase):
    def assert_all_there(self, *names):
        """The user's notes in every earlier file survive each new paper."""
        self.assertEqual(sorted(p.name for p in self.vault.iterdir()), sorted(names))
        for name in names[:-1]:
            self.assertIn("My notes.", (self.vault / name).read_text(), name)

    def add_notes(self):
        for p in self.vault.iterdir():
            p.write_text(p.read_text().replace("My notes.\n", "") + "My notes.\n")

    def test_preprints(self):
        names = [f"{NAME}{end}.md" for end in ("", "-preprint", "-preprint-2", "-preprint-3")]
        for i in range(len(names)):
            doi = f"10.1101/2024.01.01.00000{i}"
            out, code = self.run_inside(
                "add-paper.py", "--biorxiv", doi, fetch_biorxiv_jats=lambda art: None,
                fetch_biorxiv_metadata=lambda *a: {**SAME, "doi": doi})
            self.assertEqual(code, 0, out)
            self.assert_all_there(*names[:i + 1])
            self.add_notes()

    def test_publisher_pages(self):
        names = [f"{NAME}{end}.md" for end in ("", "-html", "-html-2", "-html-3")]
        page = "\n\n".join(f"## Section {i}\n\n" + "Full text of the paper. " * 100 for i in range(4))
        for i in range(len(names)):
            doi = f"10.1000/{i}"
            out, code = self.run_inside(
                "add-paper.py", "--html", "https://example.org/a", "--doi", doi, esearch_doi_to_pmid=lambda doi: None,
                _curl_get_html=lambda *a, **k: "<html></html>", extract_publisher_html=lambda *a, **k: page,
                _art_from_html_meta=lambda html, doi: {**SAME, "doi": doi})
            self.assertEqual(code, 0, out)
            self.assert_all_there(*names[:i + 1])
            self.add_notes()

    def test_pubmed_papers(self):
        self.note(f"{NAME}.md", "My notes.", title="one")
        self.note(f"{NAME}-7.md", "My notes.", title="two")
        out, code = self.run_inside(
            "add-paper.py", "7", fetch_pubmed=lambda pmid: {**SAME, "pmid": pmid},
            fetch_best_jats=lambda *a, **k: (None, None, None))
        self.assertEqual(code, 0, out)
        self.assert_all_there(f"{NAME}.md", f"{NAME}-7.md", f"{NAME}-7-2.md")


if __name__ == "__main__":
    unittest.main()
