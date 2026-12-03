"""Evidence: the clause behind every extracted value, checked by code.

The model proposes a value with a verbatim quote and a page. Two checks run
before the value is accepted:

1. Citation: the quote must appear in the document (citations.check_citation).
2. Support: the value must be stated in the quote itself. Every number in a
   duration must appear in the quoted text; a clock trigger must use words
   that name that trigger. A real quote attached to a made-up value fails.

Confidence comes from these checks, not from the model's opinion of itself.
"""

from __future__ import annotations

import re
from enum import Enum

from pydantic import BaseModel, Field

from leadline.citations import CitationStatus, check_citation, normalize
from leadline.pdf_reader import Document


class EvidenceStatus(str, Enum):
    VERIFIED = "verified"                # quote on cited page and it supports the value
    RELOCATED = "relocated"              # quote exists on another page; page corrected to the nearest
    UNSUPPORTED = "unsupported"          # quote is real but doesn't state the value
    NOT_FOUND = "not_found"              # quote isn't in the document


ACCEPTED = {EvidenceStatus.VERIFIED, EvidenceStatus.RELOCATED}
CONFIDENCE = {EvidenceStatus.VERIFIED: 0.95, EvidenceStatus.RELOCATED: 0.8,
              EvidenceStatus.UNSUPPORTED: 0.0, EvidenceStatus.NOT_FOUND: 0.0}


class Evidence(BaseModel):
    doc_id: str
    page: int
    quote: str
    status: EvidenceStatus
    confidence: float
    start: int | None = None
    end: int | None = None
    detail: str = ""
    via_context: bool = Field(False, description="Wording found just above the quote (e.g. a table header)")

    @property
    def accepted(self) -> bool:
        return self.status in ACCEPTED


_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "eighteen": 18, "twenty": 20, "thirty": 30, "sixty": 60,
}


def numbers_in(text: str) -> set[float]:
    """Numbers written in digits or as common words ('eighteen months')."""
    t = normalize(text)
    found = {float(m.replace(",", "")) for m in re.findall(r"\d+(?:[.,]\d+)?", t)}
    found |= {float(v) for w, v in _NUMBER_WORDS.items() if re.search(rf"\b{w}\b", t)}
    return found


CONTEXT_CHARS = 900  # how far above a quote to look for a table header or section title
CONTEXT_PENALTY = 0.1


def coerce_page(value) -> int | None:
    """Models send page numbers as 3, "3", "p. 3" or "Page 3"; accept them all."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        m = re.search(r"\d+", value)
        return int(m.group()) if m else None
    return None


def coerce_quote(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        return value[0]  # several quotes: check the first; one verified quote is enough
    return None


def check_evidence(doc: Document, page: int, quote: str,
                   must_contain_numbers: list[float] = (), must_match_any: list[str] = (),
                   allow_context: bool = False) -> Evidence:
    """Run the citation and support checks for one extracted value.

    With allow_context, wording that names the value may instead appear in the text just above the
    quote on the same page. That covers table rows ("UL 891 SWBD 6 28 34"), whose meaning comes from
    the column headers above them. Such evidence is accepted with slightly lower confidence.
    """
    cit = check_citation(doc, page, quote)
    status: EvidenceStatus
    detail = cit.detail
    cited_page, start, end = page, cit.start, cit.end

    if cit.status is CitationStatus.VERIFIED:
        status = EvidenceStatus.VERIFIED
    elif cit.status in (CitationStatus.WRONG_PAGE, CitationStatus.INVALID_PAGE) and cit.found_on_pages:
        # Long documents repeat boilerplate (one quote per site); use the copy nearest the cited page.
        cited_page = min(cit.found_on_pages, key=lambda n: (abs(n - page), n))
        moved = check_citation(doc, cited_page, quote)
        status, start, end = EvidenceStatus.RELOCATED, moved.start, moved.end
        detail = f"model cited page {page}; quote is on page {cited_page}"
    else:
        return Evidence(doc_id=doc.doc_id, page=page, quote=quote, status=EvidenceStatus.NOT_FOUND,
                        confidence=0.0, detail=detail or cit.status.value)

    present = numbers_in(quote)
    missing = [n for n in must_contain_numbers if float(n) not in present]
    if missing:
        return Evidence(doc_id=doc.doc_id, page=cited_page, quote=quote, status=EvidenceStatus.UNSUPPORTED,
                        confidence=0.0, start=start, end=end,
                        detail=f"value uses {missing} but the quote doesn't contain it")
    via_context = False
    if must_match_any:
        q = normalize(quote)
        if not any(re.search(p, q) for p in must_match_any):
            above = normalize(doc.page(cited_page).text[max(0, (start or 0) - CONTEXT_CHARS):start or 0])
            if allow_context and any(re.search(p, above) for p in must_match_any):
                via_context = True
                detail = (detail + "; " if detail else "") + "meaning taken from the heading above the quote"
            else:
                return Evidence(doc_id=doc.doc_id, page=cited_page, quote=quote, status=EvidenceStatus.UNSUPPORTED,
                                confidence=0.0, start=start, end=end,
                                detail="neither the quote nor the heading above it states this value"
                                if allow_context else "the quote doesn't use any wording that states this value")

    confidence = CONFIDENCE[status] - (CONTEXT_PENALTY if via_context else 0.0)
    return Evidence(doc_id=doc.doc_id, page=cited_page, quote=quote, status=status,
                    confidence=round(confidence, 2), start=start, end=end, detail=detail, via_context=via_context)
