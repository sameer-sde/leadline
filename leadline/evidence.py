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

from pydantic import BaseModel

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


def check_evidence(doc: Document, page: int, quote: str,
                   must_contain_numbers: list[float] = (), must_match_any: list[str] = ()) -> Evidence:
    """Run the citation and support checks for one extracted value."""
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
    if must_match_any:
        q = normalize(quote)
        if not any(re.search(p, q) for p in must_match_any):
            return Evidence(doc_id=doc.doc_id, page=cited_page, quote=quote, status=EvidenceStatus.UNSUPPORTED,
                            confidence=0.0, start=start, end=end,
                            detail="the quote doesn't use any wording that states this value")

    return Evidence(doc_id=doc.doc_id, page=cited_page, quote=quote, status=status,
                    confidence=CONFIDENCE[status], start=start, end=end, detail=detail)
