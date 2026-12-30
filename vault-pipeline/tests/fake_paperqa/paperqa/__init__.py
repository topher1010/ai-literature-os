"""Offline stand-in for the parts of PaperQA2 that paperqa-index.py uses.

Follows paperqa/docs.py in paper-qa 2026.2.16:
- aadd() ignores a document whose key it already holds, otherwise appends it
  under a unique docname, and never removes anything;
- delete(docname=...) frees the docname, drops the document and its texts, and
  adds the key to deleted_dockeys;
- searches skip every key in deleted_dockeys, even if it was added again.

A paper containing UNINDEXABLE fails to index, and so does everything after the
first $FAKE_PQA_FAIL_AFTER documents (an outage part-way). Each document that would be
embedded (billed) is appended to $FAKE_PQA_LOG.
"""
import hashlib
import os
from pathlib import Path


class Settings:
    def __init__(self, **kwargs):
        pass


class Doc:
    def __init__(self, docname, dockey):
        self.docname, self.dockey = docname, dockey


class Text:
    def __init__(self, text, doc):
        self.text, self.doc = text, doc


class Docs:
    def __init__(self):
        self.docs, self.texts = {}, []
        self.docnames, self.deleted_dockeys = set(), set()

    async def aadd(self, path, citation=None, dockey=None, settings=None):
        data = Path(path).read_bytes()
        if dockey is None:
            dockey = hashlib.md5(data).hexdigest()
        if dockey in self.docs:
            return None
        if b"UNINDEXABLE" in data or len(self.docs) >= int(os.environ.get("FAKE_PQA_FAIL_AFTER", 10**6)):
            raise RuntimeError("402 insufficient credits (simulated)")
        if os.environ.get("FAKE_PQA_LOG"):
            with open(os.environ["FAKE_PQA_LOG"], "a") as f:
                f.write(Path(path).name + "\n")
        base, docname, n = citation[:12], citation[:12], 0
        while docname in self.docnames:
            n += 1
            docname = f"{base}{n}"
        doc = Doc(docname, dockey)
        self.docs[dockey] = doc
        self.docnames.add(docname)
        self.texts.append(Text(data.decode("utf-8"), doc))
        return docname

    def delete(self, name=None, docname=None, dockey=None):
        doc = next((d for d in self.docs.values() if d.docname == docname), None)
        if docname is not None:
            if doc is None:
                return
            self.docnames.remove(docname)
            dockey = doc.dockey
        del self.docs[dockey]
        self.deleted_dockeys.add(dockey)
        self.texts = [t for t in self.texts if t.doc.dockey != dockey]

    def search(self, word):
        """Number of hits a query would see."""
        return sum(word in t.text for t in self.texts
                   if t.doc.dockey not in self.deleted_dockeys)
