"""Nothing in an import file is dropped without a word: DOIs are looked up,
numbers are checked against the title, and the exit code says if any is missing."""
import unittest

from sandbox import SandboxCase

PUBMED = {   # pmid: (title, doi)
    "11": ("Leptin and food intake in mice", "10.1000/leptin"),
    "22": ("Denver declaration on population and development", "10.1000/denver"),
    "33": ("Sleep and memory in older adults: a cohort study", "10.1000/sleep"),
}


class Imports(SandboxCase):
    def add(self, *args):
        def fetch(pmid):
            title, doi = PUBMED.get(pmid, (None, None))
            return title and {"pmid": pmid, "title": title, "doi": doi, "authors": ["Jane Smith"], "year": 2024}
        return self.run_inside(
            "add-paper.py", *args, fetch_pubmed=fetch, fetch_best_jats=lambda *a, **k: (None, None, None),
            esearch_doi_to_pmid=lambda doi: next((p for p, (_, d) in PUBMED.items() if d == doi.lower()), None))

    def file(self, name, text):
        path = self.root / name
        path.write_text(text)
        return str(path)

    def pmids(self):
        return sorted(line[6:] for p in self.vault.iterdir() for line in p.read_text().splitlines()
                      if line.startswith("pmid: "))

    def ris(self, *records):
        return self.file("lib.ris", "".join(
            "TY  - JOUR\n" + "".join(f"{k}  - {v}\n" for k, v in r) + "ER  - \n" for r in records))

    def test_ris_records_are_found_by_doi(self):
        out, code = self.add("--ris", self.ris(
            [("T1", "Leptin and food intake in mice"), ("DO", "https://doi.org/10.1000/LEPTIN")],
            [("TI", "Sleep and memory"), ("UR", "https://doi.org/10.1000/sleep")]))
        self.assertEqual((self.pmids(), code), (["11", "33"], 0), out)

    def test_a_ris_accession_number_must_be_this_papers_pmid(self):
        out, code = self.add("--ris", self.ris(
            [("TI", "Nursing care after surgery"), ("AN", "22")],                               # another database's number
            [("TI", "Leptin and food intake in mice"), ("AN", "22"), ("DO", "10.1000/leptin")],   # the DOI is right
            [("TI", "Sleep and Memory in Older Adults"), ("AN", "33")]))                          # without the subtitle
        self.assertEqual((self.pmids(), code), (["11", "33"], 1), out)
        self.assertIn("22 is not this paper's PMID (PubMed: 'Denver declaration", out)
        self.assertIn("NOT ADDED, no PubMed record found for 1: Nursing care after surgery", out)

    def test_a_list_may_hold_dois_and_urls(self):
        out, code = self.add("--file", self.file("ids.txt", (
            "# my list\n11  # a note\n10.1000/denver\nhttps://pubmed.ncbi.nlm.nih.gov/33/\n\n")))
        self.assertEqual((self.pmids(), code), (["11", "22", "33"], 0), out)

    def test_what_is_not_found_gives_exit_code_1(self):
        for args in (["--file", self.file("ids.txt", "11\n10.1000/unknown\nnot an id\n")],
                     ["11", "10.1000/unknown"], ["10.1000/unknown"],
                     ["--ris", self.ris([("TI", "No identifier at all")])]):
            with self.subTest(args):
                out, code = self.add(*args)
                self.assertEqual(code, 1, out)
                self.assertIn("NOT ADDED", out)

    def test_an_endnote_library_goes_through_the_same_checks(self):
        def record(title, **fields):
            inner = "".join(f"<{k.replace('_', '-')}><style>{v}</style></{k.replace('_', '-')}>" for k, v in fields.items())
            return f"<record><titles><title><style>{title}</style></title></titles>{inner}</record>"
        library = self.file("lib.xml", "<xml><records>"
                            + record("Leptin and food intake in mice", accession_num="11")
                            + record("Nursing care after surgery", accession_num="22")
                            + record("Sleep and memory", electronic_resource_num="10.1000/sleep")
                            + "</records></xml>")
        self.run_inside("parse-endnote.py", library, "--output-dir", str(self.root))
        out, code = self.add("--file", str(self.root / "endnote_pmids.txt"))
        self.assertEqual((self.pmids(), code), (["11", "33"], 1), out)


if __name__ == "__main__":
    unittest.main()
