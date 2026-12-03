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
OPZV = DOCS / "battery" / "enersys-opzv-iom-amer.pdf"
SURESET = DOCS / "switchgear" / "schneider-sureset-storage.pdf"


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


@pytest.mark.skipif(not OPZV.exists(), reason="run scripts/fetch_docs.py to download")
def test_enersys_opzv_refresh_rules_verify_against_real_text():
    from leadline.extract_rules import extract_rules
    doc = load_document(OPZV)
    answer = {"battery_refresh": [
        {"max_temp_c": 20, "interval": {"low": 12, "high": 12, "unit": "months"},
         "quote": "12 months at 68°F (20°C)", "page": 2},
        {"max_temp_c": 30, "interval": {"low": 6, "high": 6, "unit": "months"},
         "quote": "6 months at 86°F (30°C)", "page": 2},
        {"max_temp_c": 40, "interval": {"low": 3, "high": 3, "unit": "months"},
         "quote": "3 months at 104°F (40°C)", "page": 2},
        # A plausible-looking rule the manual does not contain.
        {"max_temp_c": 25, "interval": {"low": 9, "high": 9, "unit": "months"},
         "quote": "9 months at 77°F (25°C)", "page": 2}]}
    ex = extract_rules(doc, StubLLM(answer))
    assert [b.max_temp_c for b in ex.rules.battery_refresh] == [20, 30, 40]
    assert [r.field for r in ex.rejected] == ["battery_refresh"]


@pytest.mark.skipif(not (PALO_ALTO.exists() and OPZV.exists()), reason="run scripts/fetch_docs.py to download")
def test_real_model_output_formats_are_accepted():
    """Replays the formats gemini-3.5-flash-lite actually returned on 2026-12-03: page numbers as
    strings, only "high" filled in, "years" as a unit, and the warranty clause repeated once per site."""
    from leadline.extract_rules import extract_rules
    from leadline.holdover import WarrantyStart
    terms = extract_rules(load_document(PALO_ALTO), StubLLM({"warranty_clocks": [
        {"months": 12, "starts": "shipment", "quote": "IEM standard warranty is one year from the date of shipment",
         "page": str(n)} for n in (5, 13, 21, 29, 37, 45, 53)]}))
    assert terms.warranty.clocks == [terms.warranty.clocks[0]] and terms.warranty.clocks[0].months == 12
    assert terms.warranty.clocks[0].starts is WarrantyStart.SHIPMENT

    battery = extract_rules(load_document(OPZV), StubLLM({
        "battery_refresh": [{"max_temp_c": 20, "interval": {"low": None, "high": 12, "unit": "months"},
                             "quote": "■ 12 months at 68°F (20°C)", "page": "2"}],
        "periodic_tasks": [{"every": {"low": None, "high": 1, "unit": "years"}, "action": "record cell voltages",
                            "quote": "12 months at 68°F (20°C)", "page": "Page 2"}]}))
    assert battery.rules.battery_refresh[0].interval.low == 12
    # "1 year" claimed against a quote that says 12 months: the number 1 isn't there, so it's rejected.
    assert [r.field for r in battery.rejected] == ["periodic_task"]


@pytest.mark.skipif(not SURESET.exists(), reason="save the SureSeT storage page as PDF (see fetch_docs.py)")
def test_schneider_sureset_storage_rules_verify():
    from leadline.extract_rules import extract_rules
    doc = load_document(SURESET)
    ex = extract_rules(doc, StubLLM({
        "max_humidity_pct": {"value": 75, "quote": "dry (75% or less relative humidity)", "page": 4},
        "space_heaters": {"required": True, "watts_per_section": 200,
                          "quote": "minimum of 200 watts of heat per section", "page": 4},
        "inspection_thresholds": [
            {"after": {"low": 6, "high": 12, "unit": "months"}, "action": "Basic preventive maintenance",
             "quote": "Between 6 and 12 months, perform basic level preventive maintenance", "page": 6},
            {"after": {"low": 12, "high": 12, "unit": "months"}, "action": "Schneider Electric check-up",
             "quote": "Beyond 12 months, contact the local Schneider Electric Service representative", "page": 6}],
    }))
    assert not ex.rejected, [(r.field, r.reason) for r in ex.rejected]
    assert ex.rules.max_humidity_pct == 75 and ex.rules.heater_watts_per_section == 200
    assert len(ex.rules.inspection_thresholds) == 2



@pytest.mark.skipif(not OPZV.exists(), reason="run scripts/fetch_docs.py to download")
def test_once_a_year_task_is_accepted_as_12_months():
    from leadline.extract_rules import extract_rules
    out = extract_rules(load_document(OPZV), StubLLM({
        "periodic_tasks": [{"every": {"low": None, "high": 1, "unit": "years"},
                            "action": "take readings of individual cell voltages",
                            "quote": "Once a year, in addition to the above, take readings of individual cell voltages",
                            "page": "4"}],
        "space_heaters": {"required": True}}))
    assert [t.every.high for t in out.rules.periodic_tasks] == [12]
    # An uncited heater claim is still rejected: nothing about heaters was verified here.
    assert [r.field for r in out.rejected] == ["space_heaters"]
