"""Dry runs change nothing, and an outage is not a "not found"."""
import io
import os
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError

from sandbox import SCRIPTS, SandboxCase


class SyncDryRun(SandboxCase):
    def test_sync_dry_run_reports_a_duplicate_and_keeps_it(self):
        text = " ".join(f"word{i}" for i in range(60))
        self.note("Good.md", text + " and more", pmid=1, enrichment_status="pmcid", full_text="true")
        self.note("Copy.md", text, pmid=1, full_text="false")
        before = self.snapshot()
        r = self.run_script(SCRIPTS / "sync-vault.sh", "--dry-run")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot(self.nav), {})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("WOULD MOVE DUPLICATE: Copy.md", (self.logs / "sync-vault.log").read_text())

    def test_convert_dry_run_does_not_create_the_vault(self):
        r = self.run_script(SCRIPTS / "convert-vault.py", "--dry-run", VAULT_DIR=str(self.root / "new-vault"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.root / "new-vault").exists())


class EnrichPaper(SandboxCase):
    """Runs enrich-paper.py in this process so PubMed's answer can be scripted."""

    NO_RESULTS = b'{"esearchresult": {"idlist": []}}'

    def setUp(self):
        super().setUp()
        self.paper = self.note(
            "Smith_2021.md", title="A paper that this test made up entirely", authors="[Jane Smith]",
            year=2021, enrichment_status="user-supplied-xml", full_text="true")

    def enrich(self, *args, answer):
        def urlopen(url, timeout=None):
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer)

        return self.run_inside("enrich-paper.py", *args, urlopen=urlopen, RATE_LIMIT_DELAY=0)[0]

    def test_dry_run_does_not_mark_an_unmatched_paper_failed(self):
        before = self.snapshot()
        out = self.enrich("--dry-run", "--all", answer=self.NO_RESULTS)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("Would set enrichment_status: failed", out)

    def test_outage_leaves_the_paper_unchanged(self):
        before = self.snapshot()
        outages = {
            "no connection": URLError("connection refused"),
            "rate limited": HTTPError("u", 429, "Too Many Requests", {}, None),
            "server error": HTTPError("u", 503, "Unavailable", {}, None),
            "read timeout": TimeoutError("timed out"),
            "error page": b"<html>temporarily unavailable</html>",
        }
        for name, answer in outages.items():
            with self.subTest(name):
                out = self.enrich("--all", answer=answer)
                self.assertEqual(self.snapshot(), before)
                self.assertIn("1 paper(s) could not be checked", out)
        # Control: when PubMed does answer, a no-match is still recorded.
        self.enrich("--all", answer=self.NO_RESULTS)
        self.assertIn("enrichment_status: failed", self.paper.read_text())

    def test_a_refused_or_empty_reply_is_not_a_no_match(self):
        before = self.snapshot()
        for answer in (b"", *(HTTPError("u", code, "Refused", {}, None) for code in (400, 403, 408))):
            with self.subTest(answer):
                out = self.enrich("--all", answer=answer)
                self.assertEqual(self.snapshot(), before)
                self.assertIn("1 paper(s) could not be checked", out)

    def test_an_unreadable_note_does_not_stop_the_others(self):
        bad = self.vault / "Aaa.md"
        bad.write_bytes(b"---\ntitle: Mu\xf1oz\n---\nText.\n")
        (self.vault / "Dead.md").symlink_to("nowhere.md")
        out = self.enrich("--all", answer=self.NO_RESULTS)
        self.assertIn("ERROR: cannot read Aaa.md", out)
        self.assertIn("ERROR: cannot read Dead.md", out)
        self.assertIn("enrichment_status: failed", self.paper.read_text())

    @unittest.skipIf(os.geteuid() == 0, "root can write anything")
    def test_a_read_only_note_is_left_alone_and_does_not_stop_the_others(self):
        locked = self.note("Aaa.md", title="Another paper that this test made up", authors="[Bo Li]", year=2020)
        locked.chmod(0o444)
        before = locked.read_bytes()
        out = self.enrich("--all", answer=self.NO_RESULTS)
        self.assertEqual(locked.read_bytes(), before)
        self.assertIn("ERROR: Aaa.md is read-only", out)
        self.assertIn("enrichment_status: failed", self.paper.read_text())

    def test_a_failed_write_leaves_the_note_whole(self):
        before = self.snapshot()
        with mock.patch("os.fsync", side_effect=OSError(28, "No space left on device")), \
                self.assertRaises(OSError):
            self.enrich("--all", answer=self.NO_RESULTS)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
