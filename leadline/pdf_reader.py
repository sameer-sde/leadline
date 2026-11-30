"""Read source documents into pages of text that citations can point at.

Every fact Leadline reports must trace back to an exact span of an exact page.
This module produces that ground truth: one `Page` per PDF page, holding the
text exactly as extracted, numbered from 1 like a human reader would.

Supported inputs: .pdf (primary), .txt / .md (handy for tests and pasted
emails). Other formats should be converted to PDF first.
"""

from __future__ import annotations

import hashlib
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
    elif suffix in {".txt", ".md"}:
        # Form feeds split plain text into pages, like a printed email thread.
        texts = path.read_text(encoding="utf-8", errors="replace").split("\f")
    else:
        raise ValueError(f"unsupported file type {suffix!r}; convert {path.name} to PDF first")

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
