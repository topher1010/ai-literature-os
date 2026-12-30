"""Nightly tagging keeps the user's own tags and leaves valid frontmatter,
however the fields are written, and does not touch a note it cannot read."""
import unittest

from sandbox import SCRIPTS, SandboxCase

try:
    import yaml
except ImportError:
    yaml = None

REPLY = '{\n"key_findings": ["In mice, X raised Y."],\n"tags": ["exercise", "liver"]\n}'
BODY = "\n\nThe text.\n\ntags: not a field\n---\n"


@unittest.skipUnless(yaml, "needs PyYAML")
class IntegratePaper(SandboxCase):
    def setUp(self):
        super().setUp()
        self.calls = self.root / "calls.txt"
        self.calls.write_text("")
        self.claude = self.executable(self.bin / "claude-stub", (
            f"#!/bin/sh\ngrep '^title:' >> {self.calls}\ncat <<'END'\n{REPLY}\nEND\n"))

    def write(self, name, fields):
        path = self.vault / name
        path.write_text(f"---\ntitle: {name}\n{fields}\n---{BODY}", encoding="utf-8")
        return path

    def integrate(self, *args):
        r = self.run_script(SCRIPTS / "integrate-paper.sh", *args, CLAUDE_BIN=str(self.claude))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def read(self, path):
        head, body = path.read_text(encoding="utf-8")[4:].split("\n---", 1)
        self.assertEqual(body, BODY)
        return yaml.load(head, Loader=yaml.BaseLoader), head

    def test_tags_in_every_form_are_kept(self):
        forms = {
            "one line": ('tags: ["r01", "Aim 2"]', ["r01", "Aim 2"]),
            "bare": ("tags: [r01, Exercise]", ["r01", "Exercise"]),
            "block": ("tags:\n  - r01\n  - Aim 2", ["r01", "Aim 2"]),
            "block, not indented": ("tags:\n- r01\n- 'a: b'", ["r01", "a: b"]),
            "several lines": ("tags: [r01,\n  aim2,\n  ]", ["r01", "aim2"]),
            "plain text": ("tags: r01, aim2", ["r01", "aim2"]),
            "empty": ("tags:", []),
            "empty list": ("tags: []", []),
            "null": ("tags: null", []),
            "missing": ("journal: J Test", []),
        }
        for i, (form, (fields, mine)) in enumerate(forms.items()):
            with self.subTest(form):
                note = self.write(f"P{i}.md", f"{fields}\n# my comment\naliases:\n  - One\n  - tags\nyear: 2020")
                self.integrate("--batch", "20")
                fm, head = self.read(note)
                have = {t.lower() for t in mine}
                self.assertEqual(fm["tags"], mine + [t for t in ("exercise", "liver") if t not in have])
                self.assertEqual((fm["aliases"], fm["year"]), (["One", "tags"], "2020"))
                self.assertEqual(fm["key_findings"], ["In mice, X raised Y."])
                self.assertIn("integrated", fm)
                self.assertIn("\n# my comment\n", head)
                self.assertRegex(head, r'(?m)^tags: \[".*"\]$')   # the form other steps read

    def test_the_other_fields_it_writes_are_replaced_whole(self):
        for i, fields in enumerate((
                "key_findings:\n- old one\n- old two\nyear: 2020",
                'key_findings: ["old one",\n  "old two"]\nyear: 2020',
                "key_findings: >-\n  old one\n\n  old two\nyear: 2020",
                '"key_findings":\n  - old one\n"year": 2020\nintegrated:\n  - someday')):
            with self.subTest(fields):
                note = self.write(f"P{i}.md", fields)
                self.integrate("--force", note)
                fm, head = self.read(note)
                self.assertEqual(fm["key_findings"], ["In mice, X raised Y."])
                self.assertEqual(fm["year"], "2020")
                self.assertRegex(fm["integrated"], r"^\d{4}-\d\d-\d\d$")
                self.assertNotIn("old", head)

    def test_findings_that_are_not_from_the_paper_are_saved_first(self):
        saved = self.nav / "replaced-notes"
        for i, (fields, copied) in enumerate((
                ("key_findings:\n  - My own reading of figure 2.", True),
                ("key_findings: One line of mine.", True),
                ("key_findings:\n  - The text.\n  - My own reading.", True),
                ("key_findings:\n  - The text.\n  # ask Bo about this\n  - The text.", True),
                ("key_findings:\n  - The text.", False),   # taken from the abstract at intake
                ("key_findings: []", False), ("journal: J Test", False))):
            with self.subTest(fields):
                note = self.write(f"P{i}.md", fields)
                before = note.read_bytes()
                self.integrate("--dry-run", note)
                self.assertFalse((saved / note.name).exists())
                out = self.integrate(note)
                self.assertEqual(self.read(note)[0]["key_findings"], ["In mice, X raised Y."])
                self.assertEqual((saved / note.name).exists(), copied, out)
                if copied:
                    self.assertEqual((saved / note.name).read_bytes(), before)
                    self.assertIn(f"saved to {saved / note.name}", out)

    def test_without_a_copy_the_users_findings_stay(self):
        (self.nav / "replaced-notes").write_text("a file where the folder should be")
        note = self.write("P.md", "key_findings:\n  - My own reading of figure 2.")
        before = note.read_bytes()
        out = self.integrate(note)
        self.assertEqual(note.read_bytes(), before)
        self.assertIn("ERROR: P.md left alone: no copy of P.md could be saved", out)

    def test_a_note_with_broken_frontmatter_is_left_alone_and_reported(self):
        bad = {
            "A1.md": "tags: [r01]\n  - stray",
            "A2.md": "tags: [r01]\ntags: [aim2]",
            "A3.md": "tags:\n  r01: yes",
            "A4.md": "subtitle: one: two",
        }
        for name, fields in bad.items():
            self.write(name, fields)
        (self.vault / "A5.md").write_bytes(b"---\ntitle: Mu\xf1oz\n---\nText.\n")
        (self.vault / "A6.md").write_text("No frontmatter.\n")
        before = self.snapshot()
        good = self.write("Good.md", "year: 2020")
        out = self.integrate("--batch", "1")   # the bad ones must not use up the batch
        for name in before:
            self.assertEqual((self.vault / name).read_bytes(), before[name])
            self.assertIn(f"ERROR: {name} left alone: ", out)
        self.assertEqual(self.read(good)[0]["tags"], ["exercise", "liver"])
        self.assertEqual(self.calls.read_text(), "title: Good.md\n")   # and no model call


if __name__ == "__main__":
    unittest.main()
