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

    def test_a_reference_number_never_joins_a_word_or_a_value(self):
        def cite(*numbers):
            return "".join(f'<xref ref-type="bibr" rid="r">{n}</xref>' for n in numbers)

        for source, text in {
                # Not marked as raised in the source (BMJ, Gut): only the xref says it is a reference.
                f"an error of 0.05.{cite(36)} The": "an error of 0.05.[36] The",
                f"published in 2008{cite(28)} and": "published in 2008[28] and",
                f"through TLR3{cite(106)}, GLP-1{cite(43)}": "through TLR3[106], GLP-1[43]",
                f"\u22643.0.{cite('25 26')} Levels": "\u22643.0.[25, 26] Levels",
                f"seen{cite(1, 2)} and{cite(4)}\u2013{cite(7)} here": "seen[1,2] and[4\u20137] here",
                f"in 12 mice{cite('<sup>9</sup>')}": "in 12 mice[9]",
                f"mice<sup>{cite(9)},{cite(10)}</sup>": "mice[9,10]",
                # The brackets of the paper are enough, unless the number stands against a word.
                f"shown ({cite(3)}, {cite(4)}) and [{cite(5)}\u2013{cite(8)}]": "shown (3, 4) and [5\u20138]",
                f"(TLR3{cite(6)})": "(TLR3[6])",
                f"by {cite('Smith et al., 2020')} ({cite('2021')})": "by Smith et al., 2020 (2021)",
                # Raised numbers that the source does not call a reference.
                "in 2008<sup>28</sup>, mice<sup>12,13</sup>": "in 2008^28, mice^(12,13)",
                '23.5<xref ref-type="table-fn" rid="t">1</xref>': "23.5^1"}.items():
            with self.subTest(text):
                self.assertTrue(convert(f"<p>{source}</p>").endswith("\n\n" + text), convert(f"<p>{source}</p>"))

    def test_powers_isotopes_charges_and_formulas(self):
        for source, text in {
                "10<sup>\u221213.5</sup>, 10<sup>3.2</sup>, 10<sup>5</sup> cells": "10^\u221213.5, 10^3.2, 10^5 cells",
                "2<sup>\u2212\u0394\u0394Ct</sup>, (a+b)<sup>2</sup>": "2^(\u2212\u0394\u0394Ct), (a+b)^2",
                "kg m<sup>2</sup> s<sup>\u22121</sup>": "kg m^2 s^\u22121",
                "[<sup>13</sup>C]glucose, 2D <sup>1</sup>H,<sup>15</sup>N": "[^13C]glucose, 2D ^1H,^15N",
                "Ca<sup>2+</sup>, CD4<sup>+</sup>, SO<sub>4</sub><sup>2\u2212</sup>": "Ca2+, CD4+, SO4^2\u2212",
                "H<sub>2</sub>O, x<sub>i+1</sub>, log<sub>2</sub>5": "H2O, x_(i+1), log2 5",
                "20<sup>th</sup> at 37<sup>o</sup>C, Kit<sup>\u2212/\u2212</sup>": "20th at 37\u00b0C, Kit^(\u2212/\u2212)",
        }.items():
            with self.subTest(text):
                self.assertTrue(convert(f"<p>{source}</p>").endswith("\n\n" + text), convert(f"<p>{source}</p>"))

    def test_an_equation_keeps_its_meaning(self):
        a, b, c, x = (f"<mml:mi>{n}</mml:mi>" for n in "abcx")
        one, two, three = (f"<mml:mn>{n}</mml:mn>" for n in (1, 2, 3))
        plus, minus, comma = (f"<mml:mo>{o}</mml:mo>" for o in "+-,")

        def el(tag, *inner, attr=""):
            return f"<mml:{tag} {attr}>{''.join(inner)}</mml:{tag}>"

        row = lambda *inner: el("mrow", *inner)
        matrix = el("mtable", el("mtr", el("mtd", a), el("mtd", b)), el("mtr", el("mtd", c), el("mtd", x)))
        for source, text in {
                two + el("mfenced", row(a, plus, b)) + minus + c + x: "2(a+b)-c x",
                el("msup", el("mfenced", row(one, plus, x)), two): "(1+x)^2",
                el("msup", row(one, plus, x), two): "(1+x)^2",
                el("mfenced", a, b, attr='open="[" close="]"'): "[a, b]",
                el("mroot", x, three): "root(3, x)",
                el("msqrt", x, plus, one): "sqrt(x+1)",
                el("mfrac", one, row(x, plus, one)) + a: "(1/(x+1)) a",
                el("msup", el("mfrac", a, b), two): "(a/b)^2",
                a + "<mml:mo>/</mml:mo>" + el("mfrac", b, c): "a/(b/c)",
                el("mfrac", a, b, attr='linethickness="0"'): "binom(a, b)",
                el("msub", a, two) + el("mfenced", x): "a_2(x)",
                el("msub", x, row(a, plus, one)): "x_(a+1)",
                el("mover", x, "<mml:mo>\u00af</mml:mo>") + a: "bar(x) a",
                el("munderover", "<mml:mo>\u2211</mml:mo>", row(a, "<mml:mo>=</mml:mo>", one), b) + x: "\u2211_(a=1)^b x",
                el("mfenced", el("mn", "121") + comma + el("mn", "121")): "(121, 121)",
                el("mfenced", matrix): "(a, b; c, x)",
                el("mfenced", matrix, attr='open="{" close=""'): "{a, b; c, x",
                el("munder", x, "<mml:mo>_</mml:mo>") + a: "underbar(x) a",
                el("msub", "<mml:mo>\u2202</mml:mo>", a) + b: "\u2202_a b",
                "<mml:mo>[</mml:mo>" + matrix + "<mml:mo>]</mml:mo>": "[a, b; c, x]"}.items():
            with self.subTest(text):
                md = convert(f"<p>Here <inline-formula><mml:math>{source}</mml:math></inline-formula></p>")
                self.assertTrue(md.endswith("Here " + text), md)

    def test_an_equation_without_a_safe_form_leaves_a_visible_line(self):
        x = "<mml:mi>x</mml:mi>"
        unsafe = f"<mml:math><mml:mover>{x}<mml:mtext>def</mml:mtext></mml:mover></mml:math>"
        for source, text in ((unsafe, "[equation left out: it cannot be written in one line."),
                             (f"<alternatives><tex-math>$x^{{def}}$</tex-math>{unsafe}</alternatives>", "x^{def}"),
                             ("<graphic/>", "[equation left out: it is an image in the source.")):
            self.assertIn(text, convert(f"<p>Text.</p><disp-formula>{source}</disp-formula>"))

    def test_sections_at_the_end_are_kept_or_named(self):
        back = ("<back><ack><p>Thanks.</p></ack><notes><title>Data availability</title><p>In a public archive.</p></notes>"
                "<notes><sec><title>Characteristics of studies</title><p>Trial one, 30 people.</p></sec>"
                "<sec><title>Data and analyses</title><p>{}</p></sec></notes>"
                "<sec><title>Author contributions</title><p>A wrote it.</p></sec></back>")
        md = convert("<p>Text.</p>", after=back.format("Risk ratio 0.8."))
        self.assertIn("## Data availability\n\nIn a public archive.\n\n## Characteristics of studies\n\nTrial one", md)
        self.assertTrue(md.endswith("## Data and analyses\n\nRisk ratio 0.8.\n\n"
                                    "[Left out from the end of the paper: Acknowledgements; Author contributions.]"), md)
        self.assertIn("[Data and analyses left out: 10,504 words. See the original paper.]",
                      convert("<p>Text.</p>", after=back.format("word " * 10_500)))

    def test_figures_and_tables_in_a_section_at_the_end(self):   # author manuscripts
        for title in ("Figures", "Figures and Tables", "FIGURE LEGENDS", "Tables"):
            with self.subTest(title):
                md = convert("<sec><title>Results</title><p>Text.</p></sec>", after=(
                    f"<back><ack><p>Thanks.</p></ack><sec><title>{title}</title>"
                    "<fig><label>Figure 1</label><caption><p>The legend.</p></caption><graphic/></fig>"
                    "<table-wrap><label>Table 1</label><caption><p>Doses.</p></caption><table><thead><tr><th>Dose</th>"
                    "<th>Weight</th></tr></thead><tbody><tr><td>10 mg</td><td>251</td></tr></tbody></table></table-wrap>"
                    "</sec></back>"))
                self.assertIn(f"## {title}\n\n**Figure 1** The legend.\n\n**Table 1** Doses.\n\n"
                              "| Dose | Weight |\n| --- | --- |\n| 10 mg | 251 |", md)
                self.assertTrue(md.endswith("[Left out from the end of the paper: Acknowledgements.]"), md)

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
