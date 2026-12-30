"""Deleted and edited papers leave the PaperQA2 index and the neighbor file."""
import hashlib
import json
import pickle
import sqlite3
import sys
import unittest

from sandbox import FAKE_PAPERQA, SCRIPTS, SandboxCase

try:
    import numpy as np
except ImportError:
    np = None


class PaperQAIndex(SandboxCase):
    def setUp(self):
        super().setUp()
        self.log = self.root / "embedded.txt"
        self.env.update(PYTHONPATH=str(FAKE_PAPERQA), FAKE_PQA_LOG=str(self.log))
        self.sidecar = self.nav / "paperqa-index" / "indexed-files.json"
        self.pkl = self.nav / "paperqa-index" / "docs.pkl"
        self.note("Keep.md", "KEPTCLAIM", title="Keep")
        self.old = self.note("Old.md", "OLDCLAIM", title="Old")

    def index(self, *args, rc=0):
        self.log.write_text("")
        r = self.run_script(SCRIPTS / "paperqa-index.py", *args)
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        self.embedded = self.log.read_text().split()
        return r.stdout

    def hits(self, word):
        sys.path.insert(0, str(FAKE_PAPERQA))
        try:
            return pickle.loads(self.pkl.read_bytes()).search(word)
        finally:
            sys.path.remove(str(FAKE_PAPERQA))

    def make_legacy(self):
        """Turn the sidecar into the format that held only body hashes."""
        data = json.loads(self.sidecar.read_text())
        self.sidecar.write_text(json.dumps(
            {k: v["body"] if isinstance(v, dict) else v for k, v in data.items()}))

    def test_deleted_paper_leaves_the_index(self):
        self.index()
        self.assertEqual(self.hits("OLDCLAIM"), 1)
        self.old.unlink()
        self.index()
        self.assertEqual((self.hits("OLDCLAIM"), self.hits("KEPTCLAIM")), (0, 1))
        self.assertEqual(self.embedded, [])
        self.assertEqual(list(json.loads(self.sidecar.read_text())), ["Keep.md"])

    def test_edited_paper_keeps_only_its_new_text(self):
        self.index()
        self.note("Old.md", "NEWCLAIM", title="Old")
        self.index()
        self.assertEqual((self.hits("OLDCLAIM"), self.hits("NEWCLAIM")), (0, 1))
        self.assertEqual(self.embedded, ["Old.md"])

    def test_edited_paper_that_fails_to_index_keeps_its_old_text(self):
        self.index()
        self.note("Old.md", "UNINDEXABLE", title="Old")
        self.index(rc=1)
        self.assertEqual(self.hits("OLDCLAIM"), 1)
        self.note("Old.md", "NEWCLAIM", title="Old")
        self.index()
        self.assertEqual((self.hits("OLDCLAIM"), self.hits("NEWCLAIM")), (0, 1))

    def test_paper_restored_with_the_same_text_is_found_again(self):
        content = self.old.read_bytes()
        self.index()
        self.old.unlink()
        self.index()
        self.assertEqual(self.hits("OLDCLAIM"), 0)
        self.old.write_bytes(content)
        self.index()
        self.assertEqual(self.hits("OLDCLAIM"), 1)

    def test_renamed_paper_stays_and_is_not_embedded_again(self):
        self.index()
        self.old.rename(self.vault / "Renamed.md")
        self.index()
        self.assertEqual((self.hits("OLDCLAIM"), self.embedded), (1, []))
        self.assertEqual(sorted(json.loads(self.sidecar.read_text())), ["Keep.md", "Renamed.md"])

    def test_old_index_is_cleaned_without_a_rebuild_when_every_key_is_known(self):
        self.index()
        self.make_legacy()
        self.old.unlink()
        self.index()
        self.assertEqual((self.hits("OLDCLAIM"), self.hits("KEPTCLAIM"), self.embedded), (0, 1, []))
        keep = json.loads(self.sidecar.read_text())["Keep.md"]
        self.assertEqual(keep["dockey"], hashlib.md5((self.vault / "Keep.md").read_bytes()).hexdigest())

    def test_old_index_that_cannot_be_sorted_out_asks_for_one_rebuild(self):
        self.index()
        self.make_legacy()
        # Frontmatter edited since indexing: the key can no longer be worked out.
        self.note("Keep.md", "KEPTCLAIM", title="Keep", tags="[x]")
        self.old.unlink()
        for _ in range(2):   # repeats every run until the rebuild
            out = self.index(rc=1)
            self.assertIn("ERROR: the index still holds 1 deleted or outdated paper version(s)", out)
            self.assertIn("--rebuild once", out)
            self.assertEqual(self.hits("KEPTCLAIM"), 1)
        self.index("--rebuild")
        self.assertEqual((self.hits("OLDCLAIM"), self.hits("KEPTCLAIM")), (0, 1))
        self.index()

    def test_empty_vault_does_not_empty_the_index(self):
        self.index()
        before = self.snapshot(self.nav)
        for p in list(self.vault.iterdir()):
            p.unlink()
        out = self.index(rc=1)
        self.assertIn("ERROR: 2 of 2 indexed papers are not in", out)
        self.assertEqual(self.snapshot(self.nav), before)

    def test_losing_more_than_half_of_a_large_index_is_refused(self):
        for i in range(98):
            self.note(f"P{i}.md", f"text {i}", title=f"P{i}")
        self.index()   # 100 papers
        before = self.snapshot(self.nav)
        for i in range(51):
            (self.vault / f"P{i}.md").unlink()
        out = self.index(rc=1)
        self.assertIn("ERROR: 51 of 100 indexed papers are not in", out)
        self.assertEqual(self.snapshot(self.nav), before)
        self.note("P0.md", "text 0", title="P0")   # exactly half is allowed
        self.index()
        self.assertEqual(len(json.loads(self.sidecar.read_text())), 50)

    def test_an_unreadable_paper_does_not_stop_or_rebill_the_others(self):
        (self.vault / "Latin1.md").write_bytes(b"---\ntitle: Mu\xf1oz\n---\nText.\n")
        (self.vault / "Dead.md").symlink_to("nowhere.md")
        out = self.index(rc=1)
        self.assertIn("ERROR: 2 of 4 paper(s) could not be indexed", out)
        self.assertEqual(sorted(self.embedded), ["Keep.md", "Old.md"])
        self.index(rc=1)
        self.assertEqual(self.embedded, [])

    def test_a_rebuild_cut_short_does_not_go_live_and_can_go_on(self):
        self.note("Third.md", "THIRDCLAIM", title="Third")
        self.index()
        live = self.snapshot(self.pkl.parent)
        self.env["FAKE_PQA_FAIL_AFTER"] = "1"
        out = self.index("--rebuild", rc=1)
        self.assertIn("the rebuild is not finished (1 of 3 papers). The index in use is unchanged", out)
        self.assertLessEqual(live.items(), self.snapshot(self.pkl.parent).items())
        self.index()   # the nightly run neither uses it nor pays for the rest
        self.assertEqual(self.embedded, [])
        self.env["FAKE_PQA_FAIL_AFTER"] = "2"
        self.index("--rebuild", rc=1)
        self.assertEqual(self.embedded, ["Old.md"])   # Keep.md was done before
        self.assertLessEqual(live.items(), self.snapshot(self.pkl.parent).items())
        del self.env["FAKE_PQA_FAIL_AFTER"]
        self.index("--rebuild")
        self.assertEqual(self.embedded, ["Third.md"])
        self.assertEqual([self.hits(w) for w in ("KEPTCLAIM", "OLDCLAIM", "THIRDCLAIM")], [1, 1, 1])
        self.assertEqual(sorted(self.snapshot(self.pkl.parent)), ["docs.pkl", "indexed-files.json"])

    def test_a_damaged_index_is_never_rebuilt_unasked(self):
        """Embedding every paper again is billed."""
        self.index()
        good = self.snapshot(self.pkl.parent)
        for broken, content in ((self.pkl, b"not an index"), (self.sidecar, b'{"Keep'), (self.sidecar, b"null"),
                                (self.pkl, None), (self.sidecar, None)):
            with self.subTest(broken.name, content=content):
                for name, data in good.items():
                    (self.pkl.parent / name).write_bytes(data)
                broken.unlink()
                if content is not None:
                    broken.write_bytes(content)
                before = self.snapshot(self.pkl.parent)
                out = self.index(rc=1)
                self.assertEqual((self.embedded, self.snapshot(self.pkl.parent)), ([], before), out)
                self.assertRegex(out, r"ERROR: .*Nothing was changed\. Put .*--rebuild .*billed")
        self.index("--rebuild")   # asked for
        self.assertEqual(len(self.embedded), 2)
        self.assertEqual(self.hits("KEPTCLAIM"), 1)

    def test_a_damaged_unfinished_rebuild_is_not_started_over_unasked(self):
        self.index()
        for name in ("docs.pkl.partial", "indexed-files.json.partial"):
            (self.pkl.parent / name).write_text("broken")
        before = self.snapshot(self.pkl.parent)
        out = self.index("--rebuild", rc=1)
        self.assertEqual((self.embedded, self.snapshot(self.pkl.parent)), ([], before), out)
        self.assertIn("Move the two .partial files", out)

    def test_one_unreadable_paper_does_not_hold_up_a_rebuild(self):
        self.index()
        (self.vault / "Latin1.md").write_bytes(b"---\ntitle: Mu\xf1oz\n---\nText.\n")
        out = self.index("--rebuild", rc=1)   # the index in use does not have it either
        self.assertNotIn("not finished", out)
        self.assertEqual(sorted(self.snapshot(self.pkl.parent)), ["docs.pkl", "indexed-files.json"])
        self.assertEqual(self.hits("KEPTCLAIM"), 1)


@unittest.skipIf(np is None, "needs numpy")
class NeighborFile(SandboxCase):
    def setUp(self):
        super().setUp()
        self.env["EMBEDDING_DIMS"] = "4"
        self.sidecar = self.nav / "_related-papers.json"

    def embed(self, *names):
        """A QMD index in which every paper is a neighbor of every other."""
        db = sqlite3.connect(self.env["QMD_INDEX"])
        db.executescript("DROP TABLE IF EXISTS documents; DROP TABLE IF EXISTS vectors_vec_rowids;"
                         "DROP TABLE IF EXISTS vectors_vec_vector_chunks00;"
                         "CREATE TABLE documents(hash, path, collection, active);"
                         "CREATE TABLE vectors_vec_rowids(id, chunk_id, chunk_offset);"
                         "CREATE TABLE vectors_vec_vector_chunks00(vectors);")
        db.execute("INSERT INTO vectors_vec_vector_chunks00(rowid, vectors) VALUES (1, ?)",
                   (np.ones((len(names), 4), dtype=np.float32).tobytes(),))
        for i, name in enumerate(names):
            db.execute("INSERT INTO documents VALUES (?, ?, 'science', 1)", (name, name.lower()))
            db.execute("INSERT INTO vectors_vec_rowids VALUES (?, 1, ?)", (f"{name}_0", i))
        db.commit()
        db.close()

    def neighbors(self):
        return {k: sorted(n["file"] for n in v) for k, v in json.loads(self.sidecar.read_text()).items()}

    def test_deleted_papers_drop_out_and_new_ones_join_older_lists(self):
        for name in ("A.md", "B.md", "C.md"):
            self.note(name)
        self.embed("A.md", "B.md", "C.md")
        self.run_script(SCRIPTS / "relate-papers.sh")
        (self.vault / "C.md").unlink()
        self.note("D.md")
        self.embed("A.md", "B.md", "D.md")
        r = self.run_script(SCRIPTS / "relate-papers.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.neighbors(), {
            "A.md": ["B.md", "D.md"], "B.md": ["A.md", "D.md"], "D.md": ["A.md", "B.md"]})
        # The guard against a broken vector store still holds without --force.
        big = json.dumps({f"P{i}.md": [] for i in range(100)})
        self.sidecar.write_text(big)
        r = self.run_script(SCRIPTS / "relate-papers.sh")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.sidecar.read_text(), big)
        self.assertEqual(self.run_script(SCRIPTS / "relate-papers.sh", "--force").returncode, 0)
        self.assertEqual(len(self.neighbors()), 3)


if __name__ == "__main__":
    unittest.main()
