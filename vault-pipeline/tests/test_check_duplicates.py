"""The duplicate check never loses a paper: it moves certain duplicates out of
the vault and only reports files that may be different papers."""
import unittest

from sandbox import SCRIPTS, SandboxCase

LONG = "Effects of resistance training on muscle strength and walking speed in healthy older adults living at home"


class CheckDuplicates(SandboxCase):
    def setUp(self):
        super().setUp()
        self.removed = self.nav / "removed-duplicates"

    def resolve(self, *args, **env):
        return self.run_script(SCRIPTS / "check-duplicates.py", "--auto-resolve", *args, **env)

    def assert_left_in_place(self, *reasons):
        before = self.snapshot()
        r = self.resolve()
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.removed.exists())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("UNCERTAIN DUPLICATE", r.stdout)
        for reason in reasons:
            self.assertIn(reason, r.stdout)

    def test_papers_that_share_only_a_long_title_opening_are_not_duplicates(self):
        self.note("Part1.md", title=f'"{LONG}: Part I, the liver"', pmid=1, doi="10.1/part1")
        self.note("Part2.md", title=f'"{LONG}: Part II, the brain"', doi="10.1/part2", full_text="true")
        before = self.snapshot()
        r = self.resolve()
        self.assertEqual(self.snapshot(), before)
        self.assertIn("No duplicates to resolve", r.stdout)

    def test_same_title_with_different_dois_is_reported_not_moved(self):
        self.note("Published.md", title=f'"{LONG}"', pmid=1, doi="10.1/journal")
        self.note("Preprint.md", title=f'"{LONG}"', doi="10.1101/2024.01.01.123456")
        self.assert_left_in_place("different DOIs")

    def test_same_pmid_with_different_dois_is_reported_not_moved(self):
        self.note("A.md", pmid=1, doi="10.1/a")
        self.note("B.md", pmid=1, doi="10.1/b")
        self.assert_left_in_place("different DOIs")

    def test_same_doi_with_different_pmids_is_reported_not_moved(self):
        self.note("A.md", pmid=1, doi="10.1/a")
        self.note("B.md", pmid=2, doi="10.1/a")
        self.assert_left_in_place("different PMIDs")

    def test_same_title_and_two_pmids_is_reported_not_moved(self):
        for name, extra in (("A.md", {"pmid": 1}), ("B.md", {"pmid": 2}), ("C.md", {})):
            self.note(name, title='"Annual report of the example society"', **extra)
        self.assert_left_in_place("different PMIDs")

    def test_title_match_with_conflicting_year_or_authors_is_reported(self):
        self.note("A.md", title=f'"{LONG}"', pmid=1, year=2015, authors="[Jane Smith, Bo Li]")
        b = self.note("B.md", title=f'"{LONG}"', year=2022, authors="[Jane Smith]")
        self.assert_left_in_place("years differ")
        b.unlink()
        self.note("B.md", title=f'"{LONG}"', year=2015, authors="[Ana Muñoz]")
        self.assert_left_in_place("share no surname")

    def test_certain_duplicates_are_moved_and_recoverable(self):
        self.note("Keep.md", title=f'"{LONG}"', pmid=1, doi="10.1/a", year=2015, authors="[Jane Smith]")
        gone = {
            "ByPmid.md": self.note("ByPmid.md", "Handwritten notes.", pmid=1),
            "ByDoi.md": self.note("ByDoi.md", doi="https://doi.org/10.1/A"),
            "ByTitle.md": self.note("ByTitle.md", title=f'"{LONG}"', year=2015, authors="[J. Smith]"),
        }
        contents = {name: p.read_bytes() for name, p in gone.items()}
        r = self.resolve()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(self.snapshot()), ["Keep.md"])
        self.assertEqual(self.snapshot(self.removed), contents)

    def full_text_and_abstract(self, **abstract_fields):
        """A converted PDF without a PMID, and an abstract that has one."""
        self.body = "The full text of the paper. " * 300
        self.note("Pdf.md", self.body, pmid='""', title=f'"{LONG}"', authors="[Jane Smith]", year=2021,
                  journal='""', enrichment_status="failed", full_text="true", tags='["mine"]')
        self.note("Longer-file-name-of-the-abstract.md", "Only the abstract.", **{
            "pmid": 7, "title": f'"{LONG}"', "authors": "[Jane Smith, Bo Li]", "year": 2021,
            "journal": "J Test", "enrichment_status": "abstract-only", "full_text": "false", **abstract_fields})

    def test_an_abstract_with_a_pmid_never_replaces_full_text(self):
        self.full_text_and_abstract()
        before = self.snapshot()
        r = self.resolve("--dry-run")
        self.assertIn("WOULD MOVE DUPLICATE: Longer-file-name-of-the-abstract.md", r.stdout)
        self.assertEqual(self.snapshot(), before)
        r = self.resolve()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(self.snapshot()), ["Pdf.md"])
        self.assertEqual(list(self.snapshot(self.removed)), ["Longer-file-name-of-the-abstract.md"])
        text = (self.vault / "Pdf.md").read_text()
        self.assertTrue(text.endswith("\n---\n" + self.body + "\n"))
        for line in ("pmid: 7", "journal: J Test", "enrichment_status: pubmed", "full_text: true",
                     "authors: [Jane Smith]", 'tags: ["mine"]'):
            self.assertEqual(text.count(f"\n{line}\n"), 1, line)

    def test_an_abstract_mislabelled_as_full_text_is_reported_not_kept(self):
        self.full_text_and_abstract(full_text="true", enrichment_status="pubmed")
        self.assert_left_in_place("check which one holds the full text")

    def test_a_pmid_is_not_copied_on_a_title_alone(self):
        self.full_text_and_abstract(authors="[]")
        self.assert_left_in_place("no shared author confirms")

    def test_a_second_removed_copy_never_overwrites_the_first(self):
        self.note("Keep.md", pmid=1, full_text="true")
        for body in ("first", "second", "second"):
            self.note("Copy.md", body, pmid=1)
            self.resolve()
        saved = self.snapshot(self.removed)
        self.assertEqual(sorted(saved), ["Copy-2.md", "Copy.md"])   # the repeat is not stored twice
        self.assertIn(b"first", saved["Copy.md"])
        self.assertIn(b"second", saved["Copy-2.md"])

    def test_refuses_when_the_removed_folder_would_be_inside_the_vault(self):
        self.note("A.md", pmid=1, full_text="true")
        self.note("B.md", pmid=1)
        before = self.snapshot()
        r = self.resolve(NAV_DIR=str(self.vault / "nav"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(r.returncode, 2)
        self.assertIn("inside VAULT_DIR", r.stderr)


if __name__ == "__main__":
    unittest.main()
