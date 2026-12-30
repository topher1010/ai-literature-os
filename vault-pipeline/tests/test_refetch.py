"""refetch-fulltext.py recovers missing text, touches nothing of the user's, and
can be stopped and resumed."""
import importlib.util
import json
import unittest

from sandbox import SandboxCase


def prose(seed, words=200):
    return " ".join(f"{seed}word{i}" for i in range(words))


def article(n):
    return (f"<article><body><p>{prose(f'intro{n}')}</p><sec><title>Results</title><p>{prose(f'result{n}')}</p>"
            f"<fig><label>Figure 1</label><caption><p>Legend {n}.</p></caption></fig></sec></body></article>")


class Answer(str):
    """What the server sends instead of an article; true even when empty."""
    __bool__ = lambda self: True


PUBMED = ('<PubmedArticle><MedlineCitation><PMID>{0}</PMID><Article><PublicationTypeList>'
          "<PublicationType>Review</PublicationType>{1}</PublicationTypeList></Article></MedlineCitation>"
          "</PubmedArticle>")


@unittest.skipUnless(importlib.util.find_spec("yaml"), "needs PyYAML")
class Refetch(SandboxCase):
    def setUp(self):
        super().setUp()
        self.asked, self.down, self.answer = [], False, None
        for n in (1, 2, 3):
            self.old(n)

    def old(self, n, extra="", **fields):
        """What the earlier converter made: no introduction, no legend."""
        return self.note(f"P{n}.md", f"\n## Results\n\n{prose(f'result{n}')}{extra}", **{
            "pmid": n, "pmcid": f"PMC{n}", "type": "primary", "enrichment_status": "pmcid", "full_text": "true",
            "tags": "\n  - mine  # a comment", "my_field": "kept", **fields})

    def run_it(self, *args):
        def get(url, params=None):
            if (params or {}).get("db") == "pubmed":
                return "<PubmedArticleSet>" + "".join(PUBMED.format(p, "<PublicationType>Retracted Publication</PublicationType>" * (p == "2"))
                                       for p in params["id"].split(",")) + "</PubmedArticleSet>"
            if params:   # PMC; the second question goes to Europe PMC
                self.asked.append(params["id"])
            if self.down:
                raise mod_no_answer("simulated")
            return str(self.answer) if self.answer else article(params["id"])
        # The exception class belongs to the freshly loaded module.
        mod_no_answer = type("NoAnswer", (Exception,), {})
        return self.run_inside("refetch-fulltext.py", *args, get=get, NoAnswer=mod_no_answer)

    def test_dry_run_lists_and_the_real_run_uses_what_it_fetched(self):
        before = self.snapshot()
        out, code = self.run_it("--dry-run")
        self.assertEqual((self.snapshot(), code), (before, 0), out)
        self.assertIn("P1.md", out)
        self.assertIn("would become: 202 -> ", out)
        self.assertIn("+1 legends, introduction or other text without a section title", out)
        self.assertFalse((self.nav / "_refetch.json").exists())
        out, code = self.run_it()
        self.assertEqual((len(self.asked), code), (3, 0), out)   # nothing was asked for twice
        self.assertIn("updated: 3", out)

    def test_only_text_and_pubmed_fields_change(self):
        before = self.snapshot()
        out, _ = self.run_it()
        text = (self.vault / "P2.md").read_text()
        header = text.split("\n---\n")[0]
        old_header = before["P2.md"].decode().split("\n---\n")[0]
        for line in old_header.splitlines():
            self.assertIn(line if line != "type: primary" else "type: review", header.splitlines())
        self.assertIn("retracted: true", header)
        self.assertIn("intro2word7 ", text)
        self.assertIn("**Figure 1** Legend 2.", text)
        self.assertIn("RETRACTED", out)
        self.assertEqual((self.nav / "replaced-notes" / "P2.md").read_bytes(), before["P2.md"])

    def test_a_note_with_the_users_own_text_is_kept_and_listed(self):
        note = self.old(1, extra="\n\nMy own idea: compare this with the older cohort.")
        before = note.read_bytes()
        out, code = self.run_it()
        self.assertEqual((note.read_bytes(), code), (before, 0))
        self.assertIn('first: "My own idea', out)

    def test_it_stops_and_goes_on(self):
        self.run_it("--limit", "1")
        self.assertEqual(self.asked, ["1"])
        self.down = True
        out, code = self.run_it()
        self.assertEqual(code, 1, out)
        self.down = False
        self.asked.clear()
        out, code = self.run_it()
        self.assertEqual((self.asked, code), (["2", "3"], 0), out)
        self.assertIn("0 papers from PMC to do, 3 already done", self.run_it()[0])
        self.assertEqual(len(json.loads((self.nav / "_refetch.json").read_text())), 3)

    def test_it_gives_up_when_the_server_does_not_answer(self):
        for n in range(4, 10):
            self.old(n)
        self.down = True
        out, code = self.run_it()
        self.assertEqual((len(self.asked), code), (5, 1))
        self.assertIn("Stopped after 5 failures in a row", out)

    def test_an_answer_that_is_no_article_is_not_no_full_text(self):
        for answer in ("<html><body>Service unavailable</body></html>", "", "Too many requests",
                       "<eFetchResult><ERROR>Unable to obtain query</ERROR></eFetchResult>"):
            with self.subTest(answer[:20]):
                self.answer = Answer(answer)
                out, code = self.run_it("--limit", "1")
                self.assertEqual(code, 1, out)
                self.assertIn("could not be fetched", out)
                self.assertFalse((self.nav / "_refetch.json").exists())   # so it is tried again
        self.answer = Answer('<pmc-articleset><Reply Id="1" error="The following PMCID is not available: 1"/></pmc-articleset>')
        out, code = self.run_it("--limit", "1")
        self.assertEqual(code, 0, out)
        self.assertIn("no full text: 1", out)

    def test_notices_only(self):
        pdf = self.note("Pdf.md", "Text of a PDF.", pmid=2, enrichment_status="pubmed", full_text="true", type="letter")
        body = {name: data.split(b"\n---\n")[1] for name, data in self.snapshot().items()}
        out, code = self.run_it("--notices")
        self.assertEqual((self.asked, code), ([], 0), out)
        self.assertIn("FLAGGED Pdf.md: RETRACTED", out)
        self.assertIn("\ntype: letter\n", pdf.read_text())   # the user's own
        self.assertEqual({name: data.split(b"\n---\n")[1] for name, data in self.snapshot().items()}, body)
        self.assertIn("0 changed", self.run_it("--notices")[0])


if __name__ == "__main__":
    unittest.main()
