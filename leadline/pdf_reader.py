"""Read source documents into pages of text that citations can point at.

Every fact Leadline reports must trace back to an exact span of an exact page.
This module produces that ground truth: one `Page` per PDF page, holding the
text exactly as extracted, numbered from 1 like a human reader would.

Supported inputs: .pdf (primary); .html / .htm (published terms of sale and
web manuals, read as text and split into pages of ~3,000 characters at
paragraph breaks); .txt / .md (handy for tests and pasted emails).
"""

from __future__ import annotations

import hashlib
import html
import re
from html.parser import HTMLParser
from pathlib import Path

import pymupdf
from pydantic import BaseModel, Field


class Page(BaseModel):
    number: int = Field(ge=1, description="1-based page number, as printed in a PDF viewer")
    text: str


class Document(BaseModel):
    doc_id: str = Field(description="Stable id, the file name without extension")
    path: str
    sha256: str = Field(description="Fingerprint of the exact file the text came from")
    pages: list[Page]

    @property
    def page_count(self) -> int:
        return len(self.pages)

    def page(self, number: int) -> Page:
        """Return page `number` (1-based). Raises KeyError if it doesn't exist."""
        if not 1 <= number <= len(self.pages):
            raise KeyError(f"{self.doc_id} has {len(self.pages)} pages; page {number} does not exist")
        return self.pages[number - 1]


class UnreadableDocumentError(Exception):
    """The file exists but yields no usable text (e.g. a scanned image PDF)."""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


HTML_PAGE_CHARS = 3000
_BLOCK_TAGS = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table",
               "ul", "ol", "dt", "dd", "header", "footer"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg", "nav"):
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "nav"):
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_pages(markup: str, page_chars: int = HTML_PAGE_CHARS) -> list[str]:
    """Visible text of an HTML page, split into page-sized chunks at paragraph breaks."""
    parser = _TextExtractor()
    parser.feed(markup)
    text = html.unescape("".join(parser.parts))
    paragraphs = [re.sub(r"[ \t]+", " ", p).strip() for p in re.split(r"\n\s*\n|\n", text)]
    pages, current = [], ""
    for para in filter(None, paragraphs):
        if current and len(current) + len(para) > page_chars:
            pages.append(current)
            current = ""
        current += para + "\n"
    if current:
        pages.append(current)
    return pages or [""]


# PDFs exported from Calibri documents often store ligatures as unrelated glyphs: "quota\u019fon" (ti),
# "a\u014cer" (ft), "wri\u01a9en" (tt), "submi\u01abng" (tti). Repaired here so the model reads (and
# quotes) normal words; the citation checker also accepts the raw glyphs.
_GLYPHS = str.maketrans({"\u019f": "ti", "\u014c": "ft", "\u01a9": "tt", "\u01ab": "tti"})


def repair_glyphs(text: str) -> str:
    return text.translate(_GLYPHS)


def load_document(path: str | Path, doc_id: str | None = None) -> Document:
    """Load a document and return its text page by page.

    Raises FileNotFoundError if the file is missing, and UnreadableDocumentError
    if no page has any text (a scan needs OCR; we refuse rather than guess).
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        with pymupdf.open(path) as pdf:
            # sort=True orders text blocks top-to-bottom, left-to-right, which
            # keeps table rows and multi-column quotes in reading order.
            texts = [page.get_text("text", sort=True) for page in pdf]
    elif suffix in {".html", ".htm"}:
        texts = html_to_pages(path.read_text(encoding="utf-8", errors="replace"))
    elif suffix in {".txt", ".md"}:
        # Form feeds split plain text into pages, like a printed email thread.
        texts = path.read_text(encoding="utf-8", errors="replace").split("\f")
    else:
        raise ValueError(f"unsupported file type {suffix!r}; convert {path.name} to PDF first")

    texts = [repair_glyphs(t) for t in texts]
    if not any(t.strip() for t in texts):
        raise UnreadableDocumentError(
            f"{path.name}: no extractable text on any of {len(texts)} page(s); "
            "it is probably a scan and needs OCR"
        )

    return Document(
        doc_id=doc_id or path.stem,
        path=str(path),
        sha256=_sha256(path),
        pages=[Page(number=i, text=t) for i, t in enumerate(texts, start=1)],
    )
