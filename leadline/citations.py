"""Verify that a quoted clause really appears on the page it cites.

This is Leadline's anti-fabrication guarantee. The model may only report a
fact together with a verbatim quote and a page number; code then checks the
quote against the extracted page text. A quote that isn't there is rejected,
so the fact never reaches the output.

Matching is exact after normalising only what PDF extraction mangles:
line breaks and repeated spaces, words hyphenated across lines, curly quotes,
dashes, ligatures (fi, fl), and letter case. Nothing else is forgiven: a
changed number or word is a failed citation.
"""

from __future__ import annotations

import re
import unicodedata
from enum import Enum

from pydantic import BaseModel

from leadline.pdf_reader import Document

# Shorter quotes match too easily by accident ("weeks", "18 months").
MIN_QUOTE_CHARS = 12

_CHAR_MAP = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
    "“": '"', "”": '"', "„": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "−": "-",
    " ": " ", " ": " ", " ": " ", "­": "",  # soft hyphen disappears
}
# PDFs made from Calibri documents often store ligatures as unrelated glyphs:
# "quota\u019fon" (ti), "a\u014cer" (ft), "wri\u01a9en" (tt), "submi\u01abng" (tti).
_CHAR_MAP.update({"\u019f": "ti", "\u014c": "ft", "\u01a9": "tt", "\u01ab": "tti"})


def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    """Normalise `text` and return, for each output char, its index in `text`.

    The index map lets us report where a match sits in the original page text,
    so the UI can highlight the exact clause.
    """
    out: list[str] = []
    idx: list[int] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        # Word hyphenated across a line break: "manu-\nfacture" -> "manufacture".
        if ch == "-" and out and out[-1].isalpha():
            j = i + 1
            while j < n and text[j] in " \t":
                j += 1
            if j < n and text[j] == "\n":
                j += 1
                while j < n and text[j] in " \t\n":
                    j += 1
                if j < n and text[j].isalpha() and text[j].islower():
                    i = j
                    continue
        ch = _CHAR_MAP.get(ch, ch)
        if ch == "":
            i += 1
            continue
        # NFKC turns ligatures and full-width forms into plain letters.
        for c in unicodedata.normalize("NFKC", ch).lower():
            if c.isspace():
                if out and out[-1] != " ":
                    out.append(" ")
                    idx.append(i)
            else:
                out.append(c)
                idx.append(i)
        i += 1
    while out and out[-1] == " ":
        out.pop()
        idx.pop()
    return "".join(out), idx


def normalize(text: str) -> str:
    return _normalize_with_map(text)[0]


class CitationStatus(str, Enum):
    VERIFIED = "verified"            # quote found on the cited page
    WRONG_PAGE = "wrong_page"        # quote exists, but on a different page
    NOT_FOUND = "not_found"          # quote is nowhere in the document: reject the fact
    TOO_SHORT = "too_short"          # quote too short to prove anything
    INVALID_PAGE = "invalid_page"    # cited page doesn't exist


class CitationCheck(BaseModel):
    status: CitationStatus
    doc_id: str
    cited_page: int
    quote: str
    found_on_pages: list[int] = []
    # Character span of the first match in the cited page's original text.
    start: int | None = None
    end: int | None = None
    matched_text: str | None = None
    match_count_on_page: int = 0
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status is CitationStatus.VERIFIED


def _find_all(haystack: str, needle: str) -> list[int]:
    return [m.start() for m in re.finditer(re.escape(needle), haystack)]


def check_citation(doc: Document, page: int, quote: str) -> CitationCheck:
    """Check that `quote` appears on page `page` of `doc`."""
    base = {"doc_id": doc.doc_id, "cited_page": page, "quote": quote}
    needle = normalize(quote)

    if len(needle) < MIN_QUOTE_CHARS:
        return CitationCheck(
            status=CitationStatus.TOO_SHORT, **base,
            detail=f"quote has {len(needle)} characters after normalising; need at least {MIN_QUOTE_CHARS}",
        )

    found_on = [p.number for p in doc.pages if needle in normalize(p.text)]

    if not 1 <= page <= doc.page_count:
        return CitationCheck(
            status=CitationStatus.INVALID_PAGE, **base, found_on_pages=found_on,
            detail=f"{doc.doc_id} has {doc.page_count} pages",
        )

    original = doc.page(page).text
    norm, index_map = _normalize_with_map(original)
    hits = _find_all(norm, needle)

    if hits:
        first = hits[0]
        start = index_map[first]
        end = index_map[first + len(needle) - 1] + 1
        return CitationCheck(
            status=CitationStatus.VERIFIED, **base, found_on_pages=found_on,
            start=start, end=end, matched_text=original[start:end],
            match_count_on_page=len(hits),
        )

    if found_on:
        return CitationCheck(
            status=CitationStatus.WRONG_PAGE, **base, found_on_pages=found_on,
            detail=f"quote appears on page(s) {found_on}, not page {page}",
        )

    return CitationCheck(
        status=CitationStatus.NOT_FOUND, **base,
        detail="quote does not appear anywhere in the document",
    )
