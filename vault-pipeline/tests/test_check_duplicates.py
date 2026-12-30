"""The duplicate check never loses a paper: it moves a file only when its text
is already in the copy that stays, and reports everything else."""
import re
import shutil
import subprocess
import sys
import unittest

from sandbox import SCRIPTS, SandboxCase

LONG = "Effects of resistance training on muscle strength and walking speed in healthy older adults living at home"


def prose(seed, words=400):
    """Made-up text; two seeds share no run of words."""
    return " ".join(f"{seed}{i}" for i in range(words))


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

    def assert_kept(self, keep, *moved):
        r = self.resolve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(self.snapshot()), [keep])
        self.assertEqual(sorted(self.snapshot(self.removed)), sorted(moved))
        return (self.vault / keep).read_text(errors="surrogateescape")

    # ── what counts as a match ──────────────────────────────────────────────

    def test_placeholder_ids_match_nothing(self):
        for key, value in (("doi", "N/A"), ("doi", "10.1234"), ("doi", "# fill in"), ("pmid", "0"),
                           ("pmid", "unknown"), ("pmid", "# fill in"), ("pmid", "PMC123")):
            with self.subTest(f"{key}: {value}"):
                for i in range(3):
                    self.note(f"P{i}.md", prose("same"), **{key: value, "title": f'"Paper number {i}"'})
                before = self.snapshot()
                r = self.resolve()
                self.assertEqual(self.snapshot(), before)
                self.assertIn("No duplicates to resolve", r.stdout)

    def test_an_id_inside_a_nested_list_is_not_the_papers_own(self):
        self.note("A.md", prose("same"), pmid=5)
        self.note("B.md", prose("same"), title="Another paper",
                  related="\n  - title: a related paper\n    pmid: 5\n  - pmid: 5")
        before = self.snapshot()
        r = self.resolve()
        self.assertEqual(self.snapshot(), before)
        self.assertIn("No duplicates to resolve", r.stdout)

    def test_papers_that_share_only_a_long_title_opening_are_not_duplicates(self):
        self.note("Part1.md", prose("same"), title=f'"{LONG}: Part I, strength"', pmid=1)
        self.note("Part2.md", prose("same"), title=f'"{LONG}: Part II, speed"')
        before = self.snapshot()
        r = self.resolve()
        self.assertEqual(self.snapshot(), before)
        self.assertIn("No duplicates to resolve", r.stdout)

    def test_a_symlink_is_not_a_second_copy(self):
        paper = self.note("Smith.md", prose("same"), pmid=1)
        (self.vault / "Smith_2021_alias.md").symlink_to(paper.name)
        before = self.snapshot()
        r = self.resolve()
        self.assertEqual(self.snapshot(), before)
        self.assertIn("No duplicates to resolve", r.stdout)

    # ── conflicting details: report, move nothing ───────────────────────────

    def test_conflicting_details_are_reported_even_when_the_text_is_the_same(self):
        base = {"title": f'"{LONG}"', "year": 2015, "authors": "[Jane Smith, Bo Li]"}
        cases = {
            "different DOIs": ({"pmid": 1, "doi": "10.1000/a"}, {"pmid": 1, "doi": "10.1000/b"}),
            "different PMIDs": ({"pmid": 1, "doi": "10.1000/a"}, {"pmid": 2, "doi": "10.1000/a"}),
            "years differ": ({"doi": "10.1000/a"}, {"doi": "10.1000/a", "year": 2019}),
            "share no surname": ({"doi": "10.1000/a"}, {"doi": "10.1000/a", "authors": "[Ana Muñoz]"}),
            "titles differ": ({"doi": "10.1000/a"}, {"doi": "10.1000/a", "title": "Sleep and memory in birds"}),
        }
        for reason, (a, b) in cases.items():
            with self.subTest(reason):
                self.note("A.md", prose("same"), **{**base, **a})
                self.note("B.md", prose("same"), **{**base, **b})
                self.assert_left_in_place(reason)

    def test_authors_written_as_a_block_list_are_read(self):
        self.note("A.md", prose("same"), title=f'"{LONG}"', pmid=1, authors="\n  - Jane Smith\n  - Bo Li")
        self.note("B.md", prose("same"), title=f'"{LONG}"', authors="\n- Ana Muñoz")
        self.assert_left_in_place("share no surname")

    def test_same_title_and_two_pmids_is_reported_not_moved(self):
        for name, extra in (("A.md", {"pmid": 1}), ("B.md", {"pmid": 2}), ("C.md", {})):
            self.note(name, prose("same"), title='"Annual report of the example society"', **extra)
        self.assert_left_in_place("different PMIDs")

    # ── a shared ID is not proof: the text must be in the kept copy ─────────

    def test_a_supplement_with_the_articles_doi_is_not_a_duplicate(self):
        for tier in ({"full_text": "true"}, {"full_text": "true", "enrichment_status": "pmcid"}):
            with self.subTest(tier):
                self.note("Smith_2021.md", prose("article"), doi="10.1000/a", **tier)
                self.note("Smith_2021_supplement.md", prose("supplement", 900), doi="10.1000/a", full_text="true")
                self.assert_left_in_place("only 0% of the text")

    def test_reading_notes_with_the_papers_pmid_are_not_a_duplicate(self):
        self.note("Smith_2021.md", prose("article"), pmid=1, enrichment_status="pmcid", full_text="true")
        self.note("My notes on Smith.md", prose("article", 100) + " " + prose("thought", 100), pmid=1)
        self.assert_left_in_place("of the text of My notes on Smith.md is in Smith_2021.md")

    def test_too_little_text_proves_nothing(self):
        self.note("A.md", prose("article"), pmid=1, full_text="true")
        self.note("B.md", "Read this again.", pmid=1)
        self.assert_left_in_place("B.md has too little text to compare")

    def test_a_file_in_an_uncertain_group_is_not_moved_by_another_match(self):
        self.note("A.md", prose("same"), pmid=1, doi="10.1000/a")
        self.note("B.md", prose("same", 300), pmid=1, doi="10.1000/b")
        self.note("C.md", prose("same"), doi="10.1000/b")
        self.assert_left_in_place("different DOIs", "B.md is also in an uncertain group",
                                  "the files listed were not moved")

    def test_a_copy_with_a_few_notes_added_is_not_moved(self):
        for name, paper, notes in (("long paper", 5000, 1200), ("abstract", 250, 60)):
            with self.subTest(name):
                self.note("Clean.md", prose("same", 5000), pmid=1, integrated="2026-01-01", full_text="true")
                self.note("Annotated.md", prose("same", paper) + " " + prose("thought", notes), pmid=1)
                self.assert_left_in_place(f"about {notes} words of Annotated.md are not in Clean.md",
                                          "your own notes")

    def test_a_copy_that_was_kept_is_not_moved_in_the_same_run(self):
        self.note("A.md", prose("same"), pmid=1)
        self.note("B.md", prose("same"), pmid=1, doi="10.1000/a")
        self.note("C.md", prose("same"), doi="10.1000/a", enrichment_status="pmcid", full_text="true")
        r = self.resolve()
        self.assertEqual(sorted(self.snapshot()), ["B.md", "C.md"])
        self.assertIn("B.md is the copy kept for another file in this run", r.stdout)

    # ── certain duplicates ──────────────────────────────────────────────────

    def test_certain_duplicates_are_moved_and_recoverable(self):
        text = prose("same")
        self.note("Keep.md", text, title=f'"{LONG}"', pmid=1, doi="10.1000/a", year=2015, authors="[Jane Smith]")
        gone = {
            "ByPmid.md": self.note("ByPmid.md", text, pmid=1),   # a longer name must not win the tie
            "ByDoi.md": self.note("ByDoi.md", text, doi="https://doi.org/10.1000/A"),
            "ByTitle.md": self.note("ByTitle.md", text, title=f'"{LONG}"', year=2015, authors='["Smith, J."]'),
        }
        contents = {name: p.read_bytes() for name, p in gone.items()}
        self.assert_kept("Keep.md", *gone)
        self.assertEqual(self.snapshot(self.removed), contents)

    def test_a_second_removed_copy_never_overwrites_the_first(self):
        self.note("Keep.md", prose("same"), pmid=1, full_text="true")
        for end in ("first", "second", "second"):
            self.note("Copy.md", prose("same", 100) + " " + end, pmid=1)
            self.resolve()
        saved = self.snapshot(self.removed)
        self.assertEqual(sorted(saved), ["Copy-2.md", "Copy.md"])   # the repeat is not stored twice
        self.assertIn(b"first", saved["Copy.md"])
        self.assertIn(b"second", saved["Copy-2.md"])

    def test_the_better_full_text_tier_is_kept_whatever_else_it_lacks(self):
        self.note("Jats.md", prose("same", 300), doi="10.1000/a", enrichment_status="pmcid", full_text="true")
        self.note("Pdf_with_a_much_longer_name.md", prose("same", 330), doi="10.1000/a", pmid=7,
                  integrated="2026-01-01", enrichment_status="pubmed", full_text="true")
        text = self.assert_kept("Jats.md", "Pdf_with_a_much_longer_name.md")
        self.assertIn("\npmid: 7\n", text)
        self.assertIn("\nenrichment_status: pmcid\n", text)

    def full_text_and_abstract(self, words=6000, **abstract):
        """A converted PDF without a PMID, and an abstract that has one."""
        self.body = prose("paper", words)
        self.note("Pdf.md", self.body, pmid="0  # placeholder", title=f'"{LONG}"', authors="[Jane Smith]",
                  year=2021, journal='""', enrichment_status="failed", full_text="true", tags='["mine"]')
        self.note("Longer-file-name-of-the-abstract.md", "## Abstract\n\n" + prose("paper", 200), **{
            "pmid": 7, "title": f'"{LONG}"', "authors": "[Jane Smith, Bo Li]", "year": 2021,
            "journal": "J Test", "enrichment_status": "abstract-only", "full_text": "false", **abstract})

    def test_an_abstract_with_a_pmid_never_replaces_full_text(self):
        self.full_text_and_abstract()
        before = self.snapshot()
        r = self.resolve("--dry-run")
        self.assertIn("WOULD MOVE DUPLICATE: Longer-file-name-of-the-abstract.md", r.stdout)
        self.assertEqual(self.snapshot(), before)
        text = self.assert_kept("Pdf.md", "Longer-file-name-of-the-abstract.md")
        self.assertTrue(text.endswith("\n---\n" + self.body + "\n"))
        for line in ("pmid: 7", "journal: J Test", "enrichment_status: pubmed", "full_text: true",
                     "authors: [Jane Smith]", 'tags: ["mine"]'):
            self.assertEqual(text.count(f"\n{line}\n"), 1, line)
        self.assertEqual(len(re.findall("^pmid:", text, re.M)), 1)

    def test_what_the_user_added_to_a_moved_copy_goes_to_the_kept_one(self):
        self.full_text_and_abstract(
            tags="\n  - Mine\n  - grant", key_findings="\n  - One finding.", integrated="2026-01-01",
            my_rating="5\n# ask Bo about this", aliases="\n- Smith leptin",
            my_note="|\n  First thought.\n\n  Second thought, after a blank line.\n\n    Indented.")
        r = self.resolve("--dry-run")
        self.assertIn("WOULD COPY to Pdf.md: pmid, journal, tags, key_findings, integrated, my_rating, aliases, my_note, comments",
                      r.stdout)
        text = self.assert_kept("Pdf.md", "Longer-file-name-of-the-abstract.md")
        for part in ('tags: ["mine", "grant"]', "key_findings: \n  - One finding.", "integrated: 2026-01-01",
                     "my_rating: 5", "# ask Bo about this", "aliases: \n- Smith leptin", "full_text: true",
                     "my_note: |\n  First thought.\n\n  Second thought, after a blank line.\n\n    Indented."):
            self.assertEqual(text.count(f"\n{part}\n"), 1, part)

    def test_short_or_mislabelled_full_text_still_beats_an_abstract(self):
        mislabelled = {"full_text": "true", "enrichment_status": "pubmed"}
        for name, words, abstract in (("mislabelled abstract", 6000, mislabelled),
                                      ("mislabelled abstract, short paper", 700, mislabelled),
                                      ("short paper", 700, {})):
            with self.subTest(name):
                self.full_text_and_abstract(words, **abstract)
                if name == "short paper":   # and nothing says that it is full text
                    p = self.vault / "Pdf.md"
                    p.write_text(p.read_text().replace("full_text: true\n", ""))
                self.assert_kept("Pdf.md", "Longer-file-name-of-the-abstract.md")
                shutil.rmtree(self.removed)

    # ── stopping safely ─────────────────────────────────────────────────────

    def test_a_failed_write_leaves_the_full_text_whole(self):
        self.full_text_and_abstract()
        before = self.snapshot()
        # A file-size limit stands in for a full disk.
        r = subprocess.run(
            ["bash", "-c", 'ulimit -f 4; exec "$@"', "_", sys.executable,
             str(SCRIPTS / "check-duplicates.py"), "--auto-resolve"],
            env=self.env, cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ERROR: could not resolve", r.stdout)

    def test_a_kept_copy_that_is_not_utf8_keeps_its_bytes(self):
        self.full_text_and_abstract()
        pdf = self.vault / "Pdf.md"
        pdf.write_bytes(pdf.read_bytes() + b"Mu\xf1oz\n")
        text = self.assert_kept("Pdf.md", "Longer-file-name-of-the-abstract.md")
        self.assertIn("\npmid: 7\n", text)
        self.assertTrue(pdf.read_bytes().endswith(self.body.encode() + b"\nMu\xf1oz\n"))

    def test_a_run_that_would_move_much_of_the_vault_moves_nothing(self):
        for i in range(30):
            self.note(f"P{i}.md", prose(f"p{i}x"), pmid=100 + i)
        for i in range(6):
            self.note(f"P{i}_copy.md", prose(f"p{i}x", 200), pmid=100 + i)
        before = self.snapshot()
        r = self.resolve()
        self.assertEqual(r.returncode, 1)
        self.assertIn("ERROR: 6 of 36 papers look like duplicates", r.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.resolve("--dry-run").stdout.count("WOULD MOVE DUPLICATE"), 6)
        self.assertEqual(self.resolve("--allow-many").returncode, 0)
        self.assertEqual(sorted(self.snapshot(self.removed)), [f"P{i}_copy.md" for i in range(6)])

    def test_refuses_when_the_removed_folder_would_be_inside_the_vault(self):
        self.note("A.md", prose("same"), pmid=1, full_text="true")
        self.note("B.md", prose("same"), pmid=1)
        before = self.snapshot()
        r = self.resolve(NAV_DIR=str(self.vault / "nav"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(r.returncode, 2)
        self.assertIn("inside VAULT_DIR", r.stderr)


if __name__ == "__main__":
    unittest.main()
