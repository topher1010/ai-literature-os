"""The converter keeps all text of a paper, once and in order. The XML here is
made up; its structure copies what PubMed Central returns for the journals named."""
import sys
import unittest
import xml.etree.ElementTree as ET

from sandbox import SCRIPTS, SandboxCase

sys.path.insert(0, str(SCRIPTS))
try:
    from jats_text import is_full_text, jats_to_markdown
except ImportError:   # so that a run against older scripts reports failures
    is_full_text = jats_to_markdown = None

LONG = "This sentence stands for a paragraph of the paper. " * 20


def convert(body="", front="<abstract><p>The abstract.</p></abstract>", after=""):
    return jats_to_markdown(ET.fromstring(
        '<pmc-articleset><article xmlns:mml="http://www.w3.org/1998/Math/MathML"><front><article-meta>'
        f"{front}</article-meta></front><body>{body}</body>{after}</article></pmc-articleset>"))


class Converter(unittest.TestCase):
    def test_introduction_outside_a_section(self):   # PNAS, JBC, Science
        md = convert("<p>First of the introduction.</p><p>Second of it.</p>"
                     "<sec><title>Results</title><p>A result.</p></sec>")
        self.assertEqual(md, "## Abstract\n\nThe abstract.\n\n## Main text\n\nFirst of the introduction.\n\n"
                             "Second of it.\n\n## Results\n\nA result.")

    def test_text_beside_subsections_and_unknown_elements(self):
        md = convert("<sec><title>Results</title><p>Lead.</p><sec><label>2.1.</label><title>Part</title>"
                     "<p>Inner.</p></sec><p>After.</p><new-thing><p>Unknown.</p></new-thing></sec>")
        self.assertIn("## Results\n\nLead.\n\n### 2.1. Part\n\nInner.\n\nAfter.\n\nUnknown.", md)

    def test_figures_in_the_middle_of_a_paragraph_and_at_the_end(self):   # JBC; Science
        fig = ("<fig><label>Figure {0}</label><caption><title>Title {0}.</title><p>Legend {0}.</p></caption>"
               "<graphic/><p>Source data {0}.</p></fig>")
        md = convert(f"<p>Before.{fig.format(1)} After.</p>", after=f"<floats-group>{fig.format(2)}</floats-group>")
        self.assertTrue(md.endswith(
            "Before.\n\n**Figure 1** Title 1. Legend 1.\n\nSource data 1.\n\nAfter.\n\n"
            "## Figures and tables\n\n**Figure 2** Title 2. Legend 2.\n\nSource data 2."), md)
        for text in ("Legend 1.", "Legend 2.", "Source data 1."):
            self.assertEqual(md.count(text), 1)

    def test_video_and_supplement_legends(self):   # eLife, Nature
        md = convert("<p>Text.</p><media><label>Video 1.</label><caption><title>A moving cell.</title></caption></media>"
                     "<supplementary-material><label>Data S1.</label><media><caption><p>All values.</p></caption>"
                     "</media></supplementary-material>")
        self.assertIn("**Video 1.** A moving cell.", md)
        self.assertIn("**Data S1.**", md)
        self.assertEqual(md.count("All values."), 1)

    def test_table(self):
        md = convert(
            "<table-wrap><label>Table 1</label><caption><p>Doses.</p></caption><table><thead>"
            '<tr><th rowspan="2">Group</th><th colspan="2">Weight</th></tr><tr><th>Mean</th><th>SD</th></tr></thead>'
            '<tbody><tr><td rowspan="2">Mice</td><td>LRR<bold>A</bold>S</td><td>1|2</td></tr>'
            "<tr><td>5<sup>a</sup></td><td>-</td></tr></tbody></table>"
            "<table-wrap-foot><fn><label>a</label><p>Estimated.</p></fn></table-wrap-foot></table-wrap>")
        self.assertIn("**Table 1** Doses.\n\n| Group | Weight / Mean | Weight / SD |\n| --- | --- | --- |\n"
                      "| Mice | LRRAS | 1\\|2 |\n| Mice | 5^a | - |\n\na Estimated.", md)

    def test_a_table_that_does_not_convert_leaves_a_visible_line(self):
        for table, why in (("<graphic/>", "image"),
                           ("<table><tr><td>a</td></tr><tr><td>b</td><td>c</td></tr></table>", "layout")):
            md = convert(f"<p>Text.</p><table-wrap><label>Table 9</label><caption><p>Lost.</p></caption>{table}</table-wrap>")
            self.assertIn("**Table 9** Lost.", md)
            self.assertRegex(md, rf"\[Table 9 left out: .*{why}.*See the original paper\.\]")

    def test_numbers_keep_their_meaning(self):
        md = convert('<p>At 10<sup>-3</sup> M Ca<sup>2+</sup> in H<sub>2</sub>O, as shown<sup><xref ref-type="bibr">'
                     "12</xref></sup> and (<xref ref-type=\"bibr\">3</xref>), <italic>p</italic> &lt; 0.05.</p>")
        self.assertIn("At 10^-3 M Ca2+ in H2O, as shown[12] and (3), p < 0.05.", md)

    def test_a_formula_given_twice_appears_once(self):   # Springer Nature
        md = convert("<p>Here <inline-formula><alternatives><tex-math>\\documentclass{x}\\begin{document}$$x^2$$"
                     "\\end{document}</tex-math><mml:math><mml:mfrac><mml:mi>a</mml:mi><mml:msup><mml:mi>b</mml:mi>"
                     "<mml:mn>2</mml:mn></mml:msup></mml:mfrac></mml:math></alternatives></inline-formula> holds.</p>")
        self.assertIn("Here a/(b^2) holds.", md)
        self.assertNotIn("documentclass", md)

    def test_lists_boxes_and_appendix(self):
        md = convert("<p>Aims:<list><list-item><p>one</p><list><list-item><p>inner</p></list-item></list></list-item>"
                     "<list-item><p>two</p></list-item></list>as said.</p>"
                     "<boxed-text><caption><title>Box 1</title></caption><p>In the box.</p></boxed-text>",
                     after="<back><ack><p>Thanks.</p></ack><app-group><app><title>Appendix</title><p>Extra methods.</p>"
                           "</app></app-group><ref-list><ref><mixed-citation>A reference.</mixed-citation></ref></ref-list></back>")
        self.assertIn("Aims:\n\n- one\n  - inner\n- two\n\nas said.\n\nBox 1\n\nIn the box.\n\n## Appendix\n\nExtra methods.", md)
        self.assertNotIn("Thanks", md)
        self.assertNotIn("A reference", md)

    def test_abstracts(self):   # structured, with a significance statement (PNAS), and reviews in sub-articles (eLife)
        md = convert("<p>Body.</p>", front='<abstract abstract-type="executive-summary"><title>Significance</title>'
                     "<p>Why.</p></abstract><abstract><title>Abstract</title><sec><title>Methods:</title><p>How.</p></sec>"
                     "</abstract>", after="<sub-article><front-stub/><body><p>A review.</p></body></sub-article>")
        self.assertEqual(md, "## Abstract\n\n**Methods:** How.\n\n### Significance\n\nWhy.\n\n## Main text\n\nBody.")

    def test_full_text_is_told_from_an_abstract(self):
        self.assertTrue(is_full_text(convert(f"<p>{LONG}</p>")))   # no titled section at all
        self.assertFalse(is_full_text(convert("<p>Available online.</p>", front=f"<abstract><p>{LONG}</p></abstract>")))
        self.assertFalse(is_full_text(jats_to_markdown(ET.fromstring(
            f"<article><front><article-meta><abstract><p>{LONG}</p></abstract></article-meta></front></article>"))))
        self.assertFalse(is_full_text(None))


class Scripts(SandboxCase):
    XML = ("<pmc-articleset><article><front><article-meta><abstract><p>The abstract.</p></abstract></article-meta>"
           f"</front><body><p>The introduction. {LONG}</p><sec><title>Results</title><p>A result.</p></sec></body>"
           "</article></pmc-articleset>")

    def test_every_script_uses_the_converter(self):
        """Text without a section title reaches the note through each route."""
        def get(answer):
            return lambda endpoint, params, **k: self.XML if params.get("db") == "pmc" else answer
        pub = {"pmid": "7", "pmcid": "PMC7", "title": "A paper", "authors": ["Jane Smith"], "year": 2024,
               "journal": "J Test", "abstract": "The abstract."}
        self.run_inside("add-paper.py", "7", ncbi_get=get(None), fetch_pubmed=lambda pmid: dict(pub))
        self.note("Stub.md", "The abstract.", pmid=8, enrichment_status="abstract-only", full_text="false")
        self.note("Pre.md", "The abstract.", pmid=9, status="preprint", title="B", authors="[Bo Li]")
        yaml = self.run_inside("upgrade-stubs.py", "--all", ncbi_get=get(None), RATE_LIMIT_DELAY=0,
                               fetch_pmcid_for_pmid=lambda pmid: "PMC8")
        self.run_inside("upgrade-preprints.py", "--all", ncbi_get=get(None),
                        fetch_pubmed_by_pmid=lambda pmid: {**pub, "pmid": "9"})
        notes = {p.name: p.read_text() for p in self.vault.iterdir()}
        self.assertEqual(len(notes), 3, yaml)
        try:
            import yaml   # noqa: F401  (the two upgraders need it)
        except ImportError:
            notes = {k: v for k, v in notes.items() if k not in ("Stub.md", "Pre.md")}
        for name, text in notes.items():
            self.assertIn("## Main text\n\nThe introduction.", text, name)
            self.assertIn("full_text: true", text, name)


if __name__ == "__main__":
    unittest.main()
