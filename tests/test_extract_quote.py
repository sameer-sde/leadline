"""Extraction tests run against a stub model, so they need no network or API key.

The quote text below is written in the style of the public City of Vero Beach
ABB switchgear quote (drawings 4-6 weeks after PO, shipment 12-14 weeks after
approved drawings, 2 week customer approval).
"""

from datetime import date

import pymupdf
import pytest

from leadline.evidence import EvidenceStatus, numbers_in
from leadline.extract_quote import extract_quote
from leadline.llm import LLMError, Usage, parse_json_object
from leadline.pdf_reader import load_document
from leadline.quote_clock import ClockTrigger, LeadTimeEnd, ProjectTerms, Status, run_quote_clock
from leadline.workdays import Duration

PAGE_1 = """ABB Inc. Medium Voltage Switchgear Quotation
Project: Substation 7 15 kV switchgear lineup
Price valid until December 20, 2026.
"""
PAGE_2 = """Schedule
Approval Drawings - Class I & II: 4 to 6 weeks after receipt of purchase order.
Customer drawing approval time: 2 weeks to keep order timeline on schedule.
Switchgear Ready for Shipment: 12 to 14 weeks after return of approved drawings.
Quoted lead-time is approximate time after drawing approval, not after receipt of order.
Lead times are subject to change based on factory loading at time of order.
"""


class StubLLM:
    def __init__(self, response: dict | list[dict]):
        self.responses = response if isinstance(response, list) else [response]
        self.calls = 0

    def complete_json(self, system: str, user: str):
        r = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        if isinstance(r, Exception):
            raise r
        return r, Usage(model="stub", provider="stub", local=True, input_tokens=len(user) // 4,
                        output_tokens=200, latency_s=0.01, calls=1)


def good_response(**overrides) -> dict:
    r = {
        "equipment": {"value": "15 kV switchgear lineup", "quote": "Substation 7 15 kV switchgear lineup", "page": 1},
        "vendor": {"value": "ABB Inc.", "quote": "ABB Inc. Medium Voltage Switchgear Quotation", "page": 1},
        "trigger": {"value": "approved_drawings",
                    "quote": "12 to 14 weeks after return of approved drawings", "page": 2},
        "lead_time": {"low": 12, "high": 14, "unit": "weeks",
                      "quote": "Switchgear Ready for Shipment: 12 to 14 weeks after return of approved drawings",
                      "page": 2},
        "lead_time_ends": {"value": "ready_to_ship", "quote": "Switchgear Ready for Shipment", "page": 2},
        "drawings_after_po": {"low": 4, "high": 6, "unit": "week",
                              "quote": "Approval Drawings - Class I & II: 4 to 6 weeks after receipt of purchase order",
                              "page": 2},
        "assumed_review": {"low": 2, "high": 2, "unit": "weeks",
                           "quote": "Customer drawing approval time: 2 weeks", "page": 2},
        "valid_until": {"value": "2026-12-20", "quote": "Price valid until December 20, 2026", "page": 1},
        "subject_to_factory_loading": {"value": True,
                                       "quote": "subject to change based on factory loading", "page": 2},
        "rtm_after_approval": None,
        "deposit_after_po": None,
    }
    r.update(overrides)
    return r


@pytest.fixture
def quote_doc(tmp_path):
    pdf = pymupdf.open()
    for text in (PAGE_1, PAGE_2):
        pdf.new_page().insert_text((50, 72), text, fontsize=9)
    path = tmp_path / "abb-quote.pdf"
    pdf.save(path)
    return load_document(path)


def project() -> ProjectTerms:
    return ProjectTerms(required_on_site=date(2027, 6, 1), as_of=date(2026, 12, 3),
                        review=Duration.of(2, "weeks"), transit=Duration.of(1, "weeks"))


def test_good_extraction_feeds_quote_clock(quote_doc):
    ex = extract_quote(quote_doc, StubLLM(good_response()))
    assert not ex.rejected
    t = ex.terms
    assert t.trigger is ClockTrigger.APPROVED_DRAWINGS
    assert t.lead_time == Duration.between(12, 14, "weeks")
    assert t.drawings_after_po == Duration.between(4, 6, "weeks")  # "week" alias normalised
    assert t.lead_time_ends is LeadTimeEnd.READY_TO_SHIP
    assert t.valid_until == date(2026, 12, 20)
    assert t.subject_to_factory_loading
    lead = ex.field("lead_time").evidence
    assert lead.status is EvidenceStatus.VERIFIED and lead.page == 2 and lead.confidence == 0.95

    r = run_quote_clock(t, project())
    assert r.latest_safe_po == date(2026, 12, 22)
    assert r.status is Status.ON_TRACK


def test_hallucinated_number_is_rejected(quote_doc):
    # Real sentence, wrong number: the model says 16 weeks, the quote says 12 to 14.
    bad = good_response(lead_time={"low": 12, "high": 16, "unit": "weeks",
                                   "quote": "12 to 14 weeks after return of approved drawings", "page": 2})
    ex = extract_quote(quote_doc, StubLLM(bad))
    rejected = {f.name: f for f in ex.rejected}
    assert rejected["lead_time"].evidence.status is EvidenceStatus.UNSUPPORTED
    assert ex.terms is None
    assert ex.missing[0].startswith("lead_time")


def test_invented_clause_is_rejected(quote_doc):
    bad = good_response(trigger={"value": "purchase_order", "quote": "Lead time starts at receipt of order",
                                 "page": 2})
    ex = extract_quote(quote_doc, StubLLM(bad))
    assert {f.name for f in ex.rejected} == {"trigger"}
    # Without a verified trigger, Quote Clock falls back to the conservative case and asks a person.
    assert ex.terms.trigger is ClockTrigger.UNKNOWN
    r = run_quote_clock(ex.terms, project())
    assert r.needs_human_review


def test_trigger_must_match_its_quote(quote_doc):
    # The quote is real, but it describes approved drawings, not the purchase order.
    bad = good_response(trigger={"value": "purchase_order",
                                 "quote": "12 to 14 weeks after return of approved drawings", "page": 2})
    ex = extract_quote(quote_doc, StubLLM(bad))
    assert next(f for f in ex.rejected if f.name == "trigger").evidence.status is EvidenceStatus.UNSUPPORTED


def test_wrong_page_is_corrected_with_lower_confidence(quote_doc):
    moved = good_response()
    moved["lead_time"] = dict(moved["lead_time"], page=1)
    ex = extract_quote(quote_doc, StubLLM(moved))
    ev = ex.field("lead_time").evidence
    assert ev.status is EvidenceStatus.RELOCATED and ev.page == 2 and ev.confidence == 0.8


def test_date_must_appear_in_quote(quote_doc):
    bad = good_response(valid_until={"value": "2027-01-31", "quote": "Price valid until December 20, 2026",
                                     "page": 1})
    ex = extract_quote(quote_doc, StubLLM(bad))
    assert "valid_until" in {f.name for f in ex.rejected}
    assert ex.terms.valid_until is None


def test_malformed_fields_are_rejected_not_crashing(quote_doc):
    bad = good_response(assumed_review={"low": "two", "unit": "fortnights", "quote": "x", "page": 2},
                        vendor="ABB")
    ex = extract_quote(quote_doc, StubLLM(bad))
    assert {"assumed_review", "vendor"} <= {f.name for f in ex.rejected}
    assert ex.terms is not None


def test_retries_once_on_bad_json(quote_doc):
    llm = StubLLM([LLMError("not json"), good_response()])
    ex = extract_quote(quote_doc, llm)
    assert llm.calls == 2 and ex.terms is not None


def test_parse_json_tolerates_fences():
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('Sure! {"a": 1} hope that helps') == {"a": 1}


def test_numbers_in_reads_digits_and_words():
    assert {18.0, 12.0} <= numbers_in("eighteen months after shipment or 12 months after start-up")


def test_label_from_the_line_above_is_accepted_with_lower_confidence(quote_doc):
    partial = good_response(drawings_after_po={"low": 4, "high": 6, "unit": "weeks",
                                               "quote": "4 to 6 weeks after receipt of purchase order", "page": 2})
    ev = extract_quote(quote_doc, StubLLM(partial)).field("drawings_after_po").evidence
    assert ev.via_context and ev.confidence == 0.85
