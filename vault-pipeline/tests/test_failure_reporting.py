"""A failed nightly step is visible: later steps still run, the log gets an
ERROR line, the sync exits 1, and the health collector shows every ERROR."""
import shutil
import sqlite3
import unittest

from sandbox import AGENTS, FAKE_PAPERQA, SCRIPTS, SandboxCase

# script file -> name of its step in the log
STEPS = {
    "convert-vault.py": "convert",
    "check-duplicates.py": "duplicate check",
    "enrich-paper.py": "PubMed enrichment",
    "enrich-llm.py": "LLM enrichment",
    "upgrade-stubs.py": "stub upgrade",
    "upgrade-preprints.py": "preprint upgrade",
    "add-paper.py": "preprint JATS retry",
    "integrate-paper.sh": "paper integration",
    "qmd-openrouter.sh update": "qmd update",
    "qmd-openrouter.sh embed": "qmd embed",
    "relate-papers.sh": "paper relationships",
    "cluster-vault-graph.py": "topic clusters",
    "generate-index.py": "index file",
    "paperqa-index.py": "PaperQA2 index",
}


class SyncExitCode(SandboxCase):
    """The real sync-vault.sh, with every step replaced by a stub."""

    def setUp(self):
        super().setUp()
        self.steps = self.root / "scripts"
        self.steps.mkdir()
        shutil.copy(SCRIPTS / "sync-vault.sh", self.steps)
        self.calls = self.root / "calls.txt"
        for script in {s.split()[0] for s in STEPS}:
            if script.endswith(".py"):
                self.executable(self.steps / script, (
                    "import os, sys\n"
                    f"open({str(self.calls)!r}, 'a').write({script!r} + '\\n')\n"
                    f"sys.exit(7 if os.environ.get('FAIL') == {script!r} else 0)\n"))
            else:
                self.executable(self.steps / script, (
                    "#!/usr/bin/env bash\n"
                    f"me={script}; [ {script} = qmd-openrouter.sh ] && me=\"$me $1\"\n"
                    f"echo \"$me\" >> {str(self.calls)!r}\n"
                    '[ "${FAIL:-}" = "$me" ] && exit 7; exit 0\n'))
        # An abstract-only preprint, so the JATS retry step has work to do.
        self.note("Pre.md", status="preprint", doi="10.1101/2024.01.01.123456",
                  enrichment_status="abstract-only")
        db = sqlite3.connect(self.env["QMD_INDEX"])
        db.executescript("CREATE TABLE content_vectors(hash, seq);"
                         "CREATE TABLE vectors_vec_rowids(id);"
                         "CREATE TABLE documents(hash, collection, path, active);")
        db.close()

    def sync(self, fail=""):
        for f in (self.calls, self.logs / "sync-vault.log"):
            f.unlink(missing_ok=True)
        r = self.run_script(self.steps / "sync-vault.sh", FAIL=fail)
        return r, (self.logs / "sync-vault.log").read_text(), set(self.calls.read_text().splitlines())

    def test_each_failed_step_is_reported_and_the_rest_still_run(self):
        r, log, _ = self.sync()
        self.assertEqual(r.returncode, 0, log)
        self.assertNotIn("ERROR", log)
        for script, step in STEPS.items():
            with self.subTest(step):
                r, log, ran = self.sync(fail=script)
                self.assertEqual(r.returncode, 1)
                self.assertIn(f"ERROR: step '{step}' failed (exit 7)", log)
                self.assertIn(step, r.stderr)
                self.assertIn("=== Vault Sync Finished", log)
                # embed depends on update; everything else is independent.
                skipped = {"qmd-openrouter.sh embed"} if step == "qmd update" else set()
                self.assertEqual(set(STEPS) - ran, skipped)

    def test_a_failed_qmd_storage_check_is_reported(self):
        db = sqlite3.connect(self.env["QMD_INDEX"])
        db.execute("DROP TABLE vectors_vec_rowids")
        db.close()
        r, log, ran = self.sync()
        self.assertEqual(r.returncode, 1)
        self.assertIn("ERROR: step 'QMD storage check' failed", log)
        self.assertEqual(ran, set(STEPS))


class IndexerExitCode(SandboxCase):
    def test_exits_1_when_a_paper_fails_and_keeps_the_others(self):
        self.note("Good.md", title="Good")
        self.note("Bad.md", "UNINDEXABLE", title="Bad")
        r = self.run_script(SCRIPTS / "paperqa-index.py", PYTHONPATH=str(FAKE_PAPERQA))
        self.assertEqual(r.returncode, 1)
        self.assertIn("ERROR: 1 of 2 paper(s) could not be indexed", r.stdout)
        tracked = (self.nav / "paperqa-index" / "indexed-files.json").read_text()
        self.assertIn("Good.md", tracked)
        self.assertNotIn("Bad.md", tracked)


class HealthCollector(SandboxCase):
    def test_every_error_line_of_the_last_run_is_listed(self):
        late = [f"  ERROR: paper {i} failed" for i in range(20)]
        (self.logs / "sync-vault.log").write_text("\n".join([
            "=== Vault Sync Started: old ===", "ERROR: step 'from an older run' failed (exit 1)",
            "=== Vault Sync Started: new ===", "ERROR: step 'qmd update' failed (exit 1)",
            *late, "ERROR: same line", "ERROR: same line", "=== Vault Sync Finished: new ===", ""]))
        self.executable(self.bin / "crontab", "#!/bin/sh\nexit 0\n")
        self.executable(self.bin / "qmd-stub", "#!/bin/sh\nexit 0\n")
        state = self.root / "state"
        self.run_script(AGENTS / "vault-health-collect.sh", LIBRARIAN_STATE_DIR=str(state),
                        QMD_WRAPPER=str(self.bin / "qmd-stub"))
        facts = (state / "staged" / "librarian-facts.md").read_text()
        section = facts.split("## 6e 429 signal")[1].split("\n## ")[0]
        self.assertIn("ERROR: step 'qmd update' failed (exit 1)", section)
        for line in late:
            self.assertIn(line, section)
        self.assertIn("ERROR: same line  (x2)", section)
        self.assertNotIn("from an older run", section)


if __name__ == "__main__":
    unittest.main()
