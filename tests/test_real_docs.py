"""Checks against real public documents, when they have been downloaded with scripts/fetch_docs.py.

These don't call a model. They feed in the answer a correct model should give, with quotes copied from
the real PDF, and check that every quote verifies against the real extracted text. Skipped if the file
isn't present (the PDFs are third-party documents and are not committed).
"""

from datetime import date
from pathlib import Path

import pytest

from leadline.extract_quote import extract_quote
from leadline.pdf_reader import load_document
from leadline.quote_clock import ClockTrigger, ProjectTerms, run_quote_clock
from leadline.workdays import Duration
from tests.test_extract_quote import StubLLM

DOCS = Path(__file__).resolve().parent.parent / "data" / "docs"
PALO_ALTO = DOCS / "quote" / "palo-alto-iem-switchboard.pdf"


@pytest.mark.skipif(not PALO_ALTO.exists(), reason="run scripts/fetch_docs.py to download")
def test_palo_alto_iem_quote_verifies_against_real_text():
    doc = load_document(PALO_ALTO)
    answer = {
        "vendor": {"value": "IEM", "quote": "IEM Order Acceptance Procedure", "page": 3},
        "trigger": {"value": "order_acceptance",
                    "quote": "All quoted lead-times will be based on this agreed contract start date", "page": 3},
        # Table row copied from the PDF; whitespace differences are normalised by the checker.
        "lead_time": {"low": 34, "high": 34, "unit": "weeks", "quote": "UL 891 SWBD 6 28 34", "page": 3},
        "approval_excluded": {"value": True, "quote": "contingent on customer approval in the timeframe indicated",
                              "page": 3},
        "subject_to_factory_loading": {"value": True,
                                       "quote": "Lead times are estimated based on shop loading at time of quotation",
                                       "page": 3},
        # Cited on the wrong copy of the repeated quote (the PDF repeats it for each school site):
        # must be moved to the nearest page that has it, not rejected.
        "lead_time_ends": {"value": "ready_to_ship",
                           "quote": "Contract drawings, information submittals, manufacturing, and shipment schedules",
                           "page": 9},
    }
    ex = extract_quote(doc, StubLLM(answer), item_hint="switchboard")
    assert not ex.rejected, [(f.name, f.error) for f in ex.rejected]
    moved = ex.field("lead_time_ends").evidence
    assert moved.status.value == "relocated" and moved.page == 11
    assert ex.terms.trigger is ClockTrigger.ORDER_ACCEPTANCE and ex.terms.approval_excluded

    project = ProjectTerms(required_on_site=date(2027, 6, 1), as_of=date(2026, 12, 3),
                           review=Duration.of(10, "working_days"), resubmittal_rounds=1,
                           resubmittal_turnaround=Duration.of(2, "weeks"), transit=Duration.of(1, "weeks"))
    r = run_quote_clock(ex.terms, project)
    assert r.latest_safe_po is not None and r.needs_human_review


@pytest.mark.skipif(not PALO_ALTO.exists(), reason="run scripts/fetch_docs.py to download")
def test_palo_alto_hallucinated_lead_time_is_rejected():
    doc = load_document(PALO_ALTO)
    answer = {"lead_time": {"low": 28, "high": 30, "unit": "weeks", "quote": "UL 891 SWBD 6 28 34", "page": 3}}
    ex = extract_quote(doc, StubLLM(answer))
    assert ex.terms is None and ex.rejected[0].name == "lead_time"


@pytest.mark.skipif(not PALO_ALTO.exists(), reason="run scripts/fetch_docs.py to download")
def test_table_header_split_across_lines_is_not_a_quote():
    # "Initial" and "Shipment" are stacked in different lines of a table header in the PDF,
    # so the phrase "Initial Shipment" never appears as continuous text and must not verify.
    doc = load_document(PALO_ALTO)
    answer = {"lead_time": {"low": 34, "high": 34, "unit": "weeks", "quote": "UL 891 SWBD 6 28 34", "page": 3},
              "lead_time_ends": {"value": "ready_to_ship", "quote": "Initial Shipment", "page": 3}}
    ex = extract_quote(doc, StubLLM(answer))
    assert [f.name for f in ex.rejected] == ["lead_time_ends"]


@pytest.mark.skipif(not PALO_ALTO.exists(), reason="run scripts/fetch_docs.py to download")
def test_gemini_column_mixup_on_real_table_is_caught():
    """Replays a real gemini-3.5-flash-lite answer on this PDF (2026-12-03). It read the row
    'UL 891 SWBD 6 28 34' as assumed_review = 6 weeks and rtm_after_approval = 28 weeks. The numbers
    are in the row, but the column headers are 'Approval Drawings' and 'Initial Shipment Lead time',
    so both labels must be rejected, while 6 weeks of approval drawings is accepted."""
    doc = load_document(PALO_ALTO)
    row = "     UL 891 SWBD       6            28           34            1-3"
    answer = {
        "lead_time": {"low": 34, "high": 34, "unit": "weeks", "quote": row, "page": 3},
        "assumed_review": {"low": 6, "high": 6, "unit": "weeks", "quote": row, "page": 3},
        "rtm_after_approval": {"low": 28, "high": 28, "unit": "weeks", "quote": row, "page": 3},
        "drawings_after_po": {"low": 6, "high": 6, "unit": "weeks", "quote": row, "page": 3},
    }
    ex = extract_quote(doc, StubLLM(answer))
    assert {f.name for f in ex.rejected} == {"assumed_review", "rtm_after_approval"}
    drawings = ex.field("drawings_after_po").evidence
    assert drawings.via_context and drawings.confidence == 0.85
