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
        self.asked, self.down, self.answer, self.meanwhile = [], False, None, lambda: None
        for n in (1, 2, 3):
            self.old(n)

    def old(self, n, extra="", **fields):
        """What the earlier converter made: no introduction, no legend."""
        return self.note(f"P{n}.md", f"\n## Results\n\n{prose(f'result{n}')}{extra}", **{
            "pmid": n, "pmcid": f"PMC{n}", "type": "primary", "enrichment_status": "pmcid", "full_text": "true",
            "tags": "\n  - mine  # a comment", "my_field": "kept", **fields})

    def run_it(self, *args):
        def get(url, params=None, *waits):
            self.meanwhile()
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

    def test_the_converters_own_lines_are_not_taken_for_the_users_but_remarks_in_them_are(self):
        end = "[Left out from the end of the paper: Figures and Tables; Funding.]"
        table = "[Table 2 left out: it is an image in the source. See the original paper.]"
        self.answer = article(1).replace("</article>", (
            "<back><sec><title>Figures and Tables</title><table-wrap><label>Table 2</label></table-wrap></sec>"
            "<sec><title>Funding</title><p>None.</p></sec></back></article>"))
        for line, kept in ((end, False), (table, False), (end + "\n\nMy remark.", True), (end + " see [[Smith 2021]]", True),
                           (end[:-1] + " Ask Li about this.]", True), (end[:-2] + "; ask Li for the data.]", True),
                           (table + " values in [[My table]]", True), ("[I left out the controls here]", True)):
            with self.subTest(line):
                self.old(1, extra="\n\n" + line)
                out, code = self.run_it("--again", "P1.md")
                self.assertEqual(code, 0, out)
                self.assertEqual("KEPT the text of P1.md" in out, kept, out)
                self.assertEqual("**Figure 1** Legend 1." in (self.vault / "P1.md").read_text(), not kept)

    def test_a_note_changed_during_the_run_is_left_alone_and_done_next_time(self):
        """The vault is read at the start; the user writes in P2 while P1 is fetched."""
        for name, args, change in (
                ("a remark", (), lambda p: p.write_text(p.read_text() + "\nMy remark.\n")),
                ("a property", (), lambda p: p.write_text(p.read_text().replace("my_field: kept", "my_field: new"))),
                ("deleted", (), lambda p: p.unlink()),
                ("a remark", ("--notices",), lambda p: p.write_text(p.read_text() + "\nMy remark.\n")),
                ("a property", ("--notices",), lambda p: p.write_text(p.read_text().replace("my_field: kept", "my_field: new"))),
                ("deleted", ("--notices",), lambda p: p.unlink())):
            with self.subTest(name, args=args):
                (self.nav / "_refetch.json").unlink(missing_ok=True)
                for n in (1, 2, 3):
                    self.old(n)
                note, after = self.vault / "P2.md", []

                def meanwhile():
                    if not after:
                        change(note)
                        after.append(note.read_bytes() if note.exists() else None)
                self.meanwhile = meanwhile
                out, code = self.run_it(*args)
                self.assertEqual(note.read_bytes() if note.exists() else None, after[0], out)
                self.assertEqual(code, 1, out)
                self.assertIn("P2.md was changed while this command was running", out)
                for other in ("P1.md", "P3.md"):   # the rest is done
                    self.assertIn("type: review", (self.vault / other).read_text())
                if note.exists():   # and so is this one, the next time
                    out, code = self.run_it(*args)
                    self.assertEqual(code, 0, out)
                    self.assertTrue("retracted: true" in note.read_text() or "KEPT the text of P2.md" in out, out)
                    self.assertTrue("My remark." in note.read_text() or "my_field: new" in note.read_text())

    ABSTRACT_ONLY = "<article><front><article-meta><abstract><p>Only this.</p></abstract></article-meta></front></article>"

    def test_a_cached_file_without_full_text_is_not_used(self):
        cache = self.nav / "refetch-cache"
        cache.mkdir()
        for n, content in ((1, self.ABSTRACT_ONLY), (2, "<html>Service unavailable")):
            with self.subTest(content[:10]):
                (cache / f"PMC{n}.xml").write_text(content)
                out, code = self.run_it("--again", f"P{n}.md")
                self.assertEqual((self.asked.pop(), code), (str(n), 0), out)
                self.assertIn(f"intro{n}word5 ", (self.vault / f"P{n}.md").read_text())

    def outage(self, *args, pmc=None, backup=None):
        """`pmc` and `backup` say what each server does with a PMC number: return a text, or raise."""
        asked = {"pmc": [], "backup": []}

        def get(url, params=None, *waits):
            if (params or {}).get("db") == "pubmed":
                return "<PubmedArticleSet></PubmedArticleSet>"
            which = "pmc" if params else "backup"
            n = int(params["id"] if params else url.split("/")[-2][3:])
            asked[which].append(n)
            answer = (pmc if params else backup)(n)
            if answer is None:
                raise no_answer("HTTP Error 500")
            return answer
        no_answer = type("NoAnswer", (Exception,), {})
        out, code = self.run_inside("refetch-fulltext.py", *args, get=get, NoAnswer=no_answer)
        return out, code, asked

    def test_pmcs_answer_counts_when_only_the_backup_is_down(self):
        for n in range(4, 13):
            self.old(n)
        for name, broken in (("no answer", None), ("an error page", "<html>down</html>")):
            with self.subTest(name):
                (self.nav / "_refetch.json").unlink(missing_ok=True)
                out, code, asked = self.outage(pmc=lambda n: article(12) if n == 12 else self.ABSTRACT_ONLY,
                                               backup=lambda n: broken)
                self.assertEqual((code, len(asked["pmc"]), len(asked["backup"])), (0, 12, 3), out)
                self.assertIn("no full text at PMC, Europe PMC silent: 11", out)
                self.assertIn("intro12word5 ", (self.vault / "P12.md").read_text())
        self.assertIn("0 papers from PMC to do, 12 already done", self.outage()[0])

    def test_an_outage_of_pmc_is_no_answer_whatever_the_backup_says(self):
        for n in range(4, 13):
            self.old(n)
        for name, backup in (("backup down too", lambda n: None), ("backup has only the abstract", lambda n: self.ABSTRACT_ONLY)):
            with self.subTest(name):
                out, code, asked = self.outage(pmc=lambda n: None, backup=backup)
                self.assertEqual((code, len(asked["pmc"])), (1, 5), out)
                self.assertIn("Stopped after 5 failures in a row", out)
                self.assertFalse((self.nav / "_refetch.json").exists())
        out, code, _ = self.outage("--limit", "1", pmc=lambda n: None, backup=article)   # the backup has the text
        self.assertEqual(code, 0, out)
        self.assertIn("updated: 1", out)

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
