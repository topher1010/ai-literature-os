"""A correction, a comment or a supplement is never given the PubMed record of
the paper it is about, and that paper can still be added."""
import importlib.util
import unittest

from sandbox import SandboxCase

TITLE = "Leptin lowers food intake in a mouse model that this test made up"
ABSTRACT = " ".join(f"abstractword{i}" for i in range(80))
BODY = " ".join(f"bodyword{i}" for i in range(300))
PAPER = {"pmid": "1", "title": TITLE, "authors": ["Jane Smith", "Bo Lindgren"], "doi": "10.1000/a", "year": 2024,
         "journal": "J Test", "abstract": ABSTRACT, "type": "primary"}
NOTICE = {**PAPER, "pmid": "2", "title": f"Correction: {TITLE}", "doi": "10.1000/b", "abstract": "", "type": "correction notice"}
RECORDS = {"1": PAPER, "2": NOTICE}


@unittest.skipUnless(importlib.util.find_spec("yaml"), "needs PyYAML")
class Matching(SandboxCase):
    def enrich(self, body, found, **fields):
        """Run on a converted note; `found` are the PMIDs that PubMed returns for a search."""
        note = self.note("Smith_2024.md", "\n" + body, **{"pmid": '""', "title": '""', "authors": "[]", "doi": '"10.1000/a"',
                                                       "type": "primary", "full_text": "true", **fields})
        out, _ = self.run_inside("enrich-paper.py", "--all", fetch_article=lambda pmid: dict(RECORDS[pmid]),
                                 search_pmids=lambda query: ["1"] if query.endswith("[aid]") else found)
        return note.read_text(), out

    def add(self):
        return self.run_inside("add-paper.py", "1", "--dry-run", fetch_pubmed=lambda pmid: dict(PAPER),
                               fetch_best_jats=lambda *a, **k: (None, None, None))[0]

    def test_a_text_about_the_paper_is_not_the_paper(self):
        for start in (f"Correction: {TITLE}", f"Comment on: {TITLE}", f"Supplementary Information for {TITLE}",
                      f"A different view of energy balance\nEva Novak\nSee: Jane Smith, Bo Lindgren. {TITLE}"):
            with self.subTest(start):
                text, out = self.enrich(f"{start}\ndoi 10.1000/a\n{BODY}", ["1"])
                self.assertIn("REJECTED [doi] PMID 1", out)
                self.assertNotIn("pmid: 1", text)
                self.assertNotIn("10.1000/a", text.split("\n---\n")[0])   # or the paper would seem to be in the vault
                self.assertIn("Added: 1", self.add())

    def test_a_correction_gets_its_own_record(self):
        text, _ = self.enrich(f"Correction: {TITLE}\nJane Smith\ndoi 10.1000/a\n{BODY}", ["1", "2"])
        for part in ("pmid: 2", "doi: 10.1000/b", "type: correction notice"):
            self.assertIn(part, text)
        self.assertIn("Added: 1", self.add())

    def test_the_paper_itself_is_matched(self):
        text, _ = self.enrich(f"{TITLE}\nJane Smith\ndoi 10.1000/a\n{ABSTRACT}\n{BODY}", [])
        self.assertIn("pmid: 1", text)

    def test_a_record_without_an_abstract_needs_its_title_at_the_start(self):
        RECORDS["1"] = {**PAPER, "abstract": ""}
        self.addCleanup(RECORDS.update, {"1": PAPER})
        for body, matched in ((f"{TITLE}\nJane Smith\n{BODY}", True), (f"Other title\n{BODY}\n{TITLE}\nJane Smith", False),
                              (f"Correction: {TITLE}\nJane Smith\n{BODY}", False)):
            with self.subTest(body[:20]):
                self.assertEqual("pmid: 1" in self.enrich(body, [])[0], matched)

    def test_the_language_model_does_not_bring_the_doi_back(self):
        note = self.note("N.md", f"\nCorrection: {TITLE}\ndoi 10.1000/a\n{BODY}", title='""', doi='""', enrichment_status="failed")
        self.run_inside("enrich-llm.py", str(note), call_sonnet=lambda text: {
            "title": f"Correction: {TITLE}", "authors": ["Jane Smith"], "year": 2024, "journal": "J Test", "doi": "10.1000/a"})
        header = note.read_text().split("\n---\n")[0]
        self.assertIn("Correction: ", header)
        self.assertNotIn("10.1000/a", header)

    def test_a_correction_is_not_the_published_version_of_a_preprint(self):
        note = self.note("Pre.md", "Text.", title=f'"{TITLE}"', authors="[Jane Smith]", status="preprint",
                         enrichment_status="biorxiv", full_text="true")
        run = lambda ids: self.run_inside(
            "upgrade-preprints.py", "--all", ncbi_get=lambda *a: f"<r><IdList>{ids}</IdList></r>",
            fetch_pubmed_by_pmid=lambda pmid: dict(RECORDS[pmid]))[0]
        before = note.read_bytes()
        out = run("<Id>2</Id>")
        self.assertEqual(note.read_bytes(), before, out)
        run("<Id>2</Id><Id>1</Id>")
        self.assertIn("pmid: 1", note.read_text())


class Titles(SandboxCase):
    def test_a_number_in_a_reference_list_that_is_the_corrections(self):
        ris = self.root / "one.ris"
        ris.write_text(f"TY  - JOUR\nTI  - {TITLE}\nAN  - 2\nER  - \n")
        out, _ = self.run_inside("add-paper.py", "--ris", str(ris), "--dry-run", fetch_pubmed=lambda pmid: dict(RECORDS[pmid]))
        self.assertIn("2 is not this paper's PMID", out)


if __name__ == "__main__":
    unittest.main()
