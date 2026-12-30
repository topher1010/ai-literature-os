"""A text upgrade never loses content, and a paper whose lookup failed is tried
again even when its PMC number is known."""
import importlib.util
import io
import json
import unittest
from urllib.error import HTTPError

from sandbox import SandboxCase

HAS_YAML = importlib.util.find_spec("yaml") is not None


def prose(seed, words=200):
    return " ".join(f"{seed}word{i}" for i in range(words))


OLD = (f"\n## Introduction\n\n{prose('intro')}\n\n## Results\n\n{prose('result')}\n\n"
       "| Dose | Weight |\n| --- | --- |\n| 10 mg | 251 |\n| 20 mg | 342 |\n\n## References\n\n" + prose("ref", 900))


@unittest.skipUnless(HAS_YAML, "needs PyYAML")
class ContentIsCompared(SandboxCase):
    def upgrade(self, new, status="publisher-html"):
        self.unedited(self.note("P.md", OLD, pmid=1, pmcid="PMC1", enrichment_status=status, full_text="true"))
        out, code = self.run_inside("upgrade-stubs.py", "--all", RATE_LIMIT_DELAY=0, fetch_pmc_text=lambda p: new,
                                    fetch_best_jats=lambda *a, **k: (new, "pmcid", "PMC1"))
        self.assertEqual(code, 0, out)
        return "enrichment_status: pmcid" in (self.vault / "P.md").read_text(), out

    def test_a_version_that_lacks_something_is_refused_and_reported(self):
        intro, result = f"## Main text\n\n{prose('intro')}\n\n", f"## Results\n\n{prose('result', 1500)}\n\n"
        table = "| Dose | Weight |\n| --- | --- |\n| 10 mg | 251 |\n| 20 mg | 342 |\n\n"
        for name, new, reason in (
                ("introduction", result + table, 'the section "Introduction"'),
                ("table", intro + result + "[Table 1 left out: it is an image.]", "1 table(s)"),
                ("nearly everything", f"## Results\n\n{prose('other', 1500)}", "of the old text")):
            for status in ("publisher-html", "pubmed"):
                with self.subTest(name, status=status):
                    done, out = self.upgrade(new, status)
                    self.assertFalse(done)
                    self.assertIn("KEPT the text of P.md", out)
                    self.assertIn(reason, out)
        # The same content under other headings, without the reference list, is an upgrade.
        done, out = self.upgrade(intro + result + table)
        self.assertTrue(done, out)

    def test_a_preprint_keeps_its_text_but_gets_the_published_details(self):
        note = self.note("P.md", OLD, pmid=1, title="A", authors="[Jane Smith]", status="preprint",
                         enrichment_status="biorxiv", full_text="true")
        self.unedited(note)
        out, _ = self.run_inside("upgrade-preprints.py", "--all", RATE_LIMIT_DELAY=0,
                                 fetch_pmc_text=lambda p: f"## Results\n\n{prose('result', 1500)}",
                                 fetch_pubmed_by_pmid=lambda p: {"pmid": "1", "pmcid": "PMC1", "journal": "J Test"})
        self.assertIn("KEPT the text of P.md", out)
        self.assertIn("introword5 ", note.read_text())
        self.assertIn("journal: J Test", note.read_text())


class Retries(SandboxCase):
    NEW = f"## Main text\n\n{prose('full', 900)}"

    @unittest.skipUnless(HAS_YAML, "needs PyYAML")
    def test_a_known_pmc_number_does_not_stop_the_nightly_retry(self):
        note = self.note("P.md", "The abstract.", pmid=1, pmcid="PMC1", enrichment_status="abstract-only",
                         full_text="false")
        self.unedited(note)
        asked = []
        out, _ = self.run_inside("upgrade-stubs.py", "--all", "--batch", "10", RATE_LIMIT_DELAY=0,
                                 fetch_pmc_text=lambda p: asked.append(p) or self.NEW)
        self.assertEqual(asked, ["PMC1"], out)
        self.assertIn("fullword1 ", note.read_text())

    @unittest.skipUnless(HAS_YAML, "needs PyYAML")
    def test_closed_papers_do_not_take_every_slot_when_the_backup_is_down(self):
        closed = "<article><front><article-meta><abstract><p>The abstract.</p></abstract></article-meta></front></article>"
        times = self.nav / "_last-checked.json"
        names = [f"P{n}.md" for n in range(1, 5)]
        for status in ("abstract-only", "publisher-html"):
            for pmc, counts in ((200, True), (500, False), (403, False), (429, False)):
                with self.subTest(status, pmc=pmc):
                    for n, name in enumerate(names, 1):
                        self.note(name, "The abstract.", pmid=n, pmcid=f"PMC{n}", enrichment_status=status, full_text="false")
                    times.unlink(missing_ok=True)

                    def urlopen(url, timeout=None):
                        if "europepmc" in url or pmc != 200:
                            raise HTTPError(url, 500 if "europepmc" in url else pmc, "down", {}, None)
                        return io.BytesIO(closed.encode())
                    for night in (1, 2):
                        out, _ = self.run_inside("upgrade-stubs.py", "--all", "--batch", "2", RATE_LIMIT_DELAY=0, urlopen=urlopen)
                    checked = sorted(json.loads(times.read_text())["upgrade-stubs"]) if times.exists() else []
                    self.assertEqual(checked, names if counts else [], out)

    def test_adding_the_paper_again_retries_too(self):
        note = self.note("P.md", "The abstract.", pmid=1, pmcid="PMC1", tags='["mine"]',
                         enrichment_status="abstract-only", full_text="false")
        self.unedited(note)
        out, code = self.run_inside("add-paper.py", "1", fetch_best_jats=lambda *a, **k: (None, None, "PMC1"))
        self.assertEqual((code, len(self.snapshot())), (0, 1), out)
        out, code = self.run_inside("add-paper.py", "1", fetch_best_jats=lambda pmid, known_pmcid=None:
                                    (self.NEW, "pmcid", known_pmcid))
        self.assertEqual(code, 0, out)
        self.assertIn("Upgraded: 1", out)
        text = note.read_text()
        for part in ("fullword1 ", 'tags: ["mine"]', "enrichment_status: pmcid", "pmcid: PMC1"):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
