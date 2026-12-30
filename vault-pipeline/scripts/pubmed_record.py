"""
pubmed_record.py: the one reader for a PubMed <PubmedArticle> record. Used by
add-paper.py, enrich-paper.py, upgrade-preprints.py, refetch-fulltext.py and
pubmed-helper.py.

Titles and abstracts contain markup (<i>, <sup>, ...). Reading only an element's
own text stops at the first of these, so everything here goes through
inline_text(). Sections of a structured abstract keep their labels.

It also reads what kind of publication it is, and PubMed's notices about it:
retractions, expressions of concern and corrections.
"""

import re

from jats_text import inline_text

# MeSH terms too generic to be useful
GENERIC_MESH = {
    "Animals", "Mice", "Rats", "Humans", "Male", "Female", "Adult",
    "Middle Aged", "Aged", "Young Adult", "Adolescent", "Child", "Infant",
    "Mice, Inbred C57BL", "Mice, Knockout", "Mice, Transgenic",
    "Disease Models, Animal", "Rats, Sprague-Dawley", "Rats, Wistar",
    "Cells, Cultured", "Random Allocation", "Time Factors", "Body Weight",
    "Body Mass Index", "Dose-Response Relationship, Drug",
}

# The `type` of a note, from PubMed's publication types; the first match wins.
_TYPES = (
    ("retraction notice", {"Retraction Notice", "Retraction of Publication"}),
    ("correction notice", {"Published Erratum"}),
    ("expression of concern", {"Expression of Concern"}),
    ("review", {"Review", "Systematic Review", "Scoping Review", "Meta-Analysis", "Network Meta-Analysis"}),
    ("guideline", {"Guideline", "Practice Guideline"}),
    ("editorial", {"Editorial"}),
    ("comment", {"Comment"}),
    ("letter", {"Letter"}),
    ("news", {"News", "Newspaper Article"}),
    ("preprint", {"Preprint"}),
)

_NOTICES = {
    "RetractionIn": "Retracted",
    "RetractedandRepublishedIn": "Retracted and republished",
    "PartialRetractionIn": "Partially retracted",
    "ExpressionOfConcernIn": "Expression of concern",
    "ErratumIn": "Corrected",
    "CorrectedandRepublishedIn": "Corrected and republished",
    "RetractionOf": "This is the retraction of",
    "ExpressionOfConcernFor": "This is an expression of concern about",
    "ErratumFor": "This is a correction of",
}


def abstract_text(article):
    """The whole abstract on one line, with "LABEL: " before each section that
    has one. A second abstract (other language, plain summary) is used only when
    there is no main one."""
    parts = []
    for el in article.findall("MedlineCitation/Article/Abstract/AbstractText") or \
            article.findall("MedlineCitation/OtherAbstract/AbstractText"):
        text, label = inline_text(el), (el.get("Label") or "").strip().rstrip(":")
        if text:
            parts.append(f"{label}: {text}" if label and label.upper() not in ("UNLABELLED", "UNASSIGNED") else text)
    return " ".join(parts)


def without_labels(abstract):
    """An abstract without "METHODS: " and the like, for picking sentences."""
    return re.sub(r"(^|[.!?)] )[A-Z][A-Z ,/&'()-]{3,60}: ", r"\1", abstract or "")


def notices(article):
    """PubMed's notices as short lines, retractions first."""
    found = []
    for el in article.findall("MedlineCitation/CommentsCorrectionsList/CommentsCorrections"):
        kind = el.get("RefType")
        if kind in _NOTICES:
            source, pmid = el.findtext("RefSource") or "", el.findtext("PMID")
            found.append((list(_NOTICES).index(kind), f"{_NOTICES[kind]}: {source.strip()}"
                          + (f" PMID {pmid}" if pmid else "")))
    return [line for _, line in sorted(found, key=lambda f: f[0])]


def parse_article(article):
    """A <PubmedArticle> element as a dict."""
    out = {"pmid": article.findtext("MedlineCitation/PMID")}

    title = article.find("MedlineCitation/Article/ArticleTitle")
    if title is not None:
        out["title"] = inline_text(title).rstrip(".")
    out["abstract"] = abstract_text(article)

    authors = []
    for author in article.findall("MedlineCitation/Article/AuthorList/Author"):
        last = author.findtext("LastName", "")
        fore = author.findtext("ForeName", "")
        if not last:
            collective = author.find("CollectiveName")
            if collective is not None and inline_text(collective):
                authors.append(inline_text(collective))
            continue
        if fore and fore[-1].isalpha() and (len(fore) <= 2 or fore[-2] == " "):
            fore += "."
        authors.append(f"{fore} {last}".strip() if fore else last)
    out["authors"] = authors

    journal = article.find("MedlineCitation/Article/Journal")
    if journal is not None:
        out["journal"] = journal.findtext("Title", "")
        out["volume"] = journal.findtext("JournalIssue/Volume") or ""
        out["issue"] = journal.findtext("JournalIssue/Issue") or ""
        year = journal.findtext("JournalIssue/PubDate/Year") or \
            (journal.findtext("JournalIssue/PubDate/MedlineDate") or "")[:4]
        out["year"] = int(year) if year.isdigit() else None
    out["pages"] = article.findtext(".//MedlinePgn") or ""

    # The article's own list only: each cited reference has an ArticleIdList too.
    for el in article.findall("PubmedData/ArticleIdList/ArticleId"):
        key = {"doi": "doi", "pmc": "pmcid"}.get(el.get("IdType"))
        if key and el.text:
            out[key] = el.text.strip()

    major, minor = [], []
    for heading in article.findall(".//MeshHeading"):
        desc = heading.find("DescriptorName")
        if desc is not None and desc.text not in GENERIC_MESH:
            (major if desc.get("MajorTopicYN") == "Y" else minor).append(desc.text)
    out["mesh_terms"] = (major + minor)[:10]

    types = [el.text for el in article.findall("MedlineCitation/Article/PublicationTypeList/PublicationType") if el.text]
    out["publication_types"] = [t for t in types if not t.startswith("Research Support")]
    out["type"] = next((name for name, kinds in _TYPES if kinds & set(types)), "primary")
    out["notices"] = notices(article)
    out["retracted"] = "Retracted Publication" in types or out["notices"][:1] != [] \
        and out["notices"][0].startswith("Retracted")
    return out


def status_fields(art):
    """The frontmatter fields for publication type and notices. `retracted` and
    `notices` are None, and so not written, when there is nothing to say."""
    return {
        "type": art.get("type") or "primary",
        "publication_types": art.get("publication_types") or None,
        "retracted": True if art.get("retracted") else None,
        "notices": art.get("notices") or None,
    }
