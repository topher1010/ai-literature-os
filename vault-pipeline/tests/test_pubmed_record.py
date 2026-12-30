"""Whole titles and abstracts, publication types and retraction notices reach
the helper's output and the note. The records here are made up."""
import json
import unittest

from sandbox import SandboxCase


def record(pmid, title="A <i>Lep</i> paper: 10<sup>-3</sup> M.", types=("Journal Article",), notices="", abstract=None):
    abstract = abstract or ('<AbstractText Label="BACKGROUND">In <i>ob/ob</i> mice, leptin (10<sup>-3</sup> M) was '
                            'given.</AbstractText><AbstractText Label="RESULTS"><b>Weight</b> decreased in all of the '
                            "treated mice over time.</AbstractText>")
    return (f"<PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article><Journal><JournalIssue><Volume>1</Volume>"
            f"<PubDate><Year>2024</Year></PubDate></JournalIssue><Title>J Test</Title></Journal><ArticleTitle>{title}"
            f"</ArticleTitle><Abstract>{abstract}</Abstract><AuthorList><Author><LastName>Smith</LastName><ForeName>Jane"
            "</ForeName></Author></AuthorList><PublicationTypeList>"
            + "".join(f"<PublicationType>{t}</PublicationType>" for t in types) +
            f"</PublicationTypeList></Article><CommentsCorrectionsList>{notices}</CommentsCorrectionsList>"
            "</MedlineCitation><PubmedData><ArticleIdList><ArticleId IdType=\"doi\">10.1000/own</ArticleId></ArticleIdList>"
            "<ReferenceList><Reference><ArticleIdList><ArticleId IdType=\"doi\">10.1000/cited</ArticleId>"
            "<ArticleId IdType=\"pmc\">PMC99</ArticleId></ArticleIdList></Reference></ReferenceList></PubmedData>"
            "</PubmedArticle>")


def notice(kind, source, pmid):
    return (f'<CommentsCorrections RefType="{kind}"><RefSource>{source}</RefSource><PMID>{pmid}</PMID>'
            "</CommentsCorrections>")


RETRACTED = dict(types=("Journal Article", "Research Support, N.I.H., Extramural", "Retracted Publication"),
                 notices=notice("ErratumIn", "J Test. 2024;2.", 50) + notice("CommentIn", "J Test. 2024;3.", 51)
                 + notice("RetractionIn", "J Test. 2025;4.", 52))
QUESTIONED = dict(types=("Journal Article", "Review"), notices=notice("ExpressionOfConcernIn", "J Test. 2025;5.", 53))


def reply(*records):
    return f"<PubmedArticleSet>{''.join(records)}</PubmedArticleSet>"


class Helper(SandboxCase):
    def fetch(self, *records):
        out, code = self.run_inside("pubmed-helper.py", "fetch", "1", "2",
                                    ncbi_get=lambda *a: reply(*records).encode())
        self.assertEqual(code, 0, out)
        return json.loads(out[out.index("["):]), out

    def test_title_and_abstract_are_whole(self):
        (paper,), out = self.fetch(record(1))
        self.assertEqual(paper["title"], "A Lep paper: 10^-3 M")
        self.assertEqual(paper["abstract"], "BACKGROUND: In ob/ob mice, leptin (10^-3 M) was given. "
                                            "RESULTS: Weight decreased in all of the treated mice over time.")
        self.assertEqual((paper["doi"], paper["pmcid"], paper["authors"]), ("10.1000/own", "", ["Smith J"]))
        self.assertIn("no record for: 2", out)

    def test_notices_are_shown(self):
        (bad, doubtful), _ = self.fetch(record(1, **RETRACTED), record(2, **QUESTIONED))
        self.assertIs(bad["retracted"], True)
        self.assertIn("RETRACTED", bad["WARNING"])
        self.assertEqual(bad["notices"], ["Retracted: J Test. 2025;4. PMID 52", "Corrected: J Test. 2024;2. PMID 50"])
        self.assertIs(doubtful["retracted"], False)
        self.assertNotIn("WARNING", doubtful)
        self.assertEqual(doubtful["notices"], ["Expression of concern: J Test. 2025;5. PMID 53"])
        self.assertEqual(doubtful["publication_types"], ["Journal Article", "Review"])


class Notes(SandboxCase):
    FLAGS = ("type: primary", "retracted: true", 'publication_types: ["Journal Article", "Retracted Publication"]',
             'notices: ["Retracted: J Test. 2025;4. PMID 52", "Corrected: J Test. 2024;2. PMID 50"]')

    def add(self, **kwargs):
        out, code = self.run_inside("add-paper.py", "1", ncbi_get=lambda *a, **k: reply(record(1, **kwargs)),
                                    fetch_best_jats=lambda *a, **k: (None, None, None))
        self.assertEqual(code, 0, out)
        note = next(self.vault.iterdir())
        return note.read_text(), out

    def test_intake_flags_a_retraction(self):
        text, out = self.add(**RETRACTED)
        for line in self.FLAGS:
            self.assertIn(f"\n{line}\n", text)
        self.assertIn("WARNING: PMID 1 IS RETRACTED", out)

    def test_intake_records_a_review_and_leaves_out_empty_fields(self):
        text, _ = self.add(types=("Journal Article", "Systematic Review"))
        self.assertIn("\ntype: review\n", text)
        self.assertNotIn("retracted:", text)
        self.assertNotIn("notices:", text)
        self.assertIn('title: "A Lep paper: 10^-3 M"', text)
        self.assertIn("BACKGROUND: In ob/ob mice", text)
        self.assertIn('- "Weight decreased in all of the treated mice over time."', text)   # a finding has no label

    def test_enrichment_adds_the_flags_and_keeps_a_type_the_user_set(self):
        for mine, expected in (("primary", "review"), ("grant report", "grant report")):
            with self.subTest(mine):
                note = self.note("P.md", "A Lep paper: 10^-3 M. By Smith.", title='"A Lep paper: 10^-3 M"',
                                 doi="10.1000/own", type=mine)
                self.run_inside("enrich-paper.py", str(note), RATE_LIMIT_DELAY=0, search_pmids=lambda q: ["1"],
                                ncbi_get=lambda *a: reply(record(1, types=("Review", "Retracted Publication"),
                                                                notices=RETRACTED["notices"])))
                text = note.read_text()
                self.assertIn(f"\ntype: {expected}\n", text)
                self.assertIn("\nretracted: true\n", text)
                self.assertIn(self.FLAGS[3], text)


class EndNote(SandboxCase):
    def test_a_title_with_an_italic_word_is_whole(self):   # the same fault: only the first run of text was read
        xml = self.root / "lib.xml"
        xml.write_text("<xml><records><record><titles><title><style>Loss of </style><style>Lep</style><style> in mice"
                       "</style></title></titles></record></records></xml>")
        out, _ = self.run_inside("parse-endnote.py", str(xml), "--stats-only")
        self.assertIn("Loss of Lep in mice", out)


if __name__ == "__main__":
    unittest.main()
