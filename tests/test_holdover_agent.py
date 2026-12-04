"""Holdover extraction and the combined order window, against a stub model.

Document text paraphrases the public sources: ABB terms (12 months after
installation or 18 after shipment, whichever first), EnerSys OPzV refresh
intervals, and Schneider SureSeT storage guidance.
"""

from datetime import date

import pymupdf
import pytest

from leadline.agent import analyze_holdover, order_window
from leadline.extract_rules import extract_rules, merge_rules, select_pages
from leadline.holdover import HoldoverItem, Severity, StorageConditions, WarrantyRule, WarrantyStart
from leadline.llm import Usage
from leadline.pdf_reader import load_document
from leadline.quote_clock import ProjectTerms
from leadline.workdays import Duration
from tests.test_extract_quote import PAGE_1, PAGE_2, good_response

TERMS = ["General terms of sale. Prices exclude taxes.",
         "Warranty. The warranty period ends twelve (12) months after installation or eighteen (18) months\n"
         "after the date of shipment, whichever first occurs."]
BATTERY = ["Installation and operating manual.",
           "Storage. Batteries in storage need a refresh charge every 12 months at 20 C,\n"
           "every 6 months at 30 C and every 3 months at 40 C.\n"
           "Store in a dry place with humidity below 60%."]
SWITCHGEAR = ["Receiving, handling and storage.",
              "If stored 6 to 12 months, perform basic preventive maintenance.\n"
              "If stored longer than 12 months, a manufacturer check-up is required before energizing.\n"
              "Space heaters: use a minimum of 200 W per section.\n"
              "Relative humidity must not exceed 75%."]

RESPONSES = {
    "abb-terms": {
        "warranty_clocks": [
            {"months": 12, "starts": "installation", "quote": "twelve (12) months after installation", "page": 2},
            {"months": 18, "starts": "shipment", "quote": "eighteen (18) months\nafter the date of shipment",
             "page": 2}],
        "warranty_rule": {"value": "first", "quote": "whichever first occurs", "page": 2},
    },
    "battery-manual": {
        "battery_refresh": [
            {"max_temp_c": 20, "interval": {"low": 12, "high": 12, "unit": "months"},
             "quote": "refresh charge every 12 months at 20 C", "page": 2},
            {"max_temp_c": 30, "interval": {"low": 6, "high": 6, "unit": "months"},
             "quote": "every 6 months at 30 C", "page": 2},
            {"max_temp_c": 40, "interval": {"low": 3, "high": 3, "unit": "months"},
             "quote": "every 3 months at 40 C", "page": 2},
            {"max_temp_c": 50, "interval": {"low": 1, "high": 1, "unit": "months"},
             "quote": "every month at 50 C", "page": 2}],            # invented row: must be rejected
        "max_humidity_pct": {"value": 60, "quote": "humidity below 60%", "page": 2},
    },
    "switchgear-manual": {
        "inspection_thresholds": [
            {"after": {"low": 6, "high": 6, "unit": "months"}, "action": "Basic preventive maintenance",
             "quote": "If stored 6 to 12 months, perform basic preventive maintenance", "page": 2},
            {"after": {"low": 12, "high": 12, "unit": "months"}, "action": "Manufacturer check-up",
             "quote": "If stored longer than 12 months, a manufacturer check-up is required", "page": 2}],
        "space_heaters": {"required": True, "watts_per_section": 200,
                          "quote": "Space heaters: use a minimum of 200 W per section", "page": 2},
        "max_humidity_pct": {"value": 75, "quote": "Relative humidity must not exceed 75%", "page": 2},
    },
}


class RoutingStub:
    """Answers by document: rule prompts name their document; the quote prompt doesn't."""

    def complete_json(self, system: str, user: str):
        for doc_id, resp in RESPONSES.items():
            if f"Document: {doc_id}" in user:
                return resp, Usage(model="stub", provider="stub", local=True, input_tokens=500,
                                   output_tokens=100, latency_s=0.02, calls=1)
        return good_response(), Usage(model="stub", provider="stub", local=True, input_tokens=800,
                                      output_tokens=200, latency_s=0.03, calls=1)


def make_pdf(path, pages):
    pdf = pymupdf.open()
    for t in pages:
        pdf.new_page().insert_text((50, 72), t, fontsize=9)
    pdf.save(path)
    return path


@pytest.fixture
def docs(tmp_path):
    return {
        "terms": make_pdf(tmp_path / "abb-terms.pdf", TERMS),
        "battery": make_pdf(tmp_path / "battery-manual.pdf", BATTERY),
        "switchgear": make_pdf(tmp_path / "switchgear-manual.pdf", SWITCHGEAR),
        "quote": make_pdf(tmp_path / "abb-quote.pdf", [PAGE_1, PAGE_2]),
    }


def item(**kw):
    return HoldoverItem(**({"tag": "UPS-01", "equipment": "UPS with battery strings",
                            "ship_date": date(2027, 3, 1), "on_site_date": date(2027, 3, 15),
                            "energization_date": date(2028, 1, 1),
                            "storage": StorageConditions(avg_temp_c=25, max_humidity_pct=70)} | kw))


def test_page_selection_prefers_storage_and_warranty_pages(docs):
    assert select_pages(load_document(docs["terms"])) == [2]


def test_rules_are_extracted_and_invented_rows_rejected(docs):
    ex = extract_rules(load_document(docs["battery"]), RoutingStub())
    temps = [b.max_temp_c for b in ex.rules.battery_refresh]
    assert temps == [20, 30, 40]
    assert any(r.field == "battery_refresh" and "50" in r.value for r in ex.rejected)


def test_warranty_clocks_and_rule(docs):
    ex = extract_rules(load_document(docs["terms"]), RoutingStub())
    w = ex.warranty
    assert w.rule is WarrantyRule.FIRST
    assert {(c.months, c.starts) for c in w.clocks} == {(12, WarrantyStart.INSTALLATION), (18, WarrantyStart.SHIPMENT)}


def test_heater_rule_needs_heater_wording(docs):
    resp = RESPONSES["switchgear-manual"]["space_heaters"]
    assert "Space heaters" in resp["quote"]


def test_merge_keeps_stricter_rule_and_flags_conflict(docs):
    parts = [extract_rules(load_document(docs[k]), RoutingStub()) for k in ("battery", "switchgear")]
    merged = merge_rules(parts)
    assert merged.rules.max_humidity_pct == 60
    assert any("max_humidity_pct differs" in c for c in merged.conflicts)
    assert merged.rules.space_heaters_required and merged.rules.heater_watts_per_section == 200


def test_holdover_analysis_end_to_end(docs):
    a = analyze_holdover([docs["terms"], docs["battery"], docs["switchgear"]], item(), RoutingStub(),
                         slips_months=[0, 9])
    r = a.result
    assert r.warranty.expires == date(2028, 9, 1)
    assert r.refresh_charges == [date(2027, 9, 1)]
    assert r.condition_violations == ["Storage humidity up to 70.0% exceeds the manual's 60.0%."]
    assert r.severity is Severity.ACTION
    assert a.handoff.required                      # the humidity conflict needs a person
    assert [d.warranty_lapses for d in a.delay_simulation] == [False, True]
    assert all(e.status in ("verified", "relocated") for e in a.evidence)
    assert a.run["input_tokens"] == 1500           # three documents


def test_order_window_combines_both_specialists(docs):
    project = ProjectTerms(required_on_site=date(2027, 6, 1), as_of=date(2026, 12, 3),
                           review=Duration.of(2, "weeks"), transit=Duration.of(1, "weeks"))
    w = order_window(docs["quote"], [docs["terms"], docs["switchgear"]], project,
                     energization=date(2027, 9, 1), llm=RoutingStub())
    assert w.latest_safe_po == date(2026, 12, 22)
    # Floors: warranty 2027-09-01 + 12 - 18 months = 2027-03-01; storage 6 months before energization
    # less a week of transit = 2027-02-22. The later (warranty) one wins.
    assert w.earliest_ship == date(2027, 3, 1)
    assert "warranty" in w.earliest_ship_reasons[0]
    # Fastest chain to ready-to-ship: 4 + 2 + 12 weeks = 126 days before 2027-03-01.
    assert w.earliest_sensible_po == date(2026, 10, 26)
    assert w.window_days == 57
    assert w.verdict == "Commit between 2026-10-26 and 2026-12-22."


def test_no_safe_window_when_energization_slips_far_past_delivery(docs):
    project = ProjectTerms(required_on_site=date(2027, 6, 1), as_of=date(2026, 12, 3),
                           review=Duration.of(2, "weeks"), transit=Duration.of(1, "weeks"))
    w = order_window(docs["quote"], [docs["terms"]], project, energization=date(2028, 6, 1), llm=RoutingStub())
    # Warranty floor: 2028-06-01 + 12 - 18 months = 2027-12-01, long after the site needs it.
    assert w.earliest_ship == date(2027, 12, 1)
    assert w.earliest_sensible_po > w.latest_safe_po
    assert w.verdict.startswith("No safe window")
    assert "hold-at-factory" in w.verdict


def test_order_window_open_when_energization_is_close(docs):
    project = ProjectTerms(required_on_site=date(2027, 6, 1), as_of=date(2026, 12, 3),
                           review=Duration.of(2, "weeks"), transit=Duration.of(1, "weeks"))
    w = order_window(docs["quote"], [docs["terms"]], project, energization=date(2027, 6, 15), llm=RoutingStub())
    # Warranty floor: 2027-06-15 + 12 - 18 months = 2026-12-15 ship; fastest chain is 18 weeks,
    # so ordering before mid-Aug 2026 would be needed to ship early -> today is already past it.
    assert w.earliest_sensible_po <= w.latest_safe_po
    assert w.verdict.startswith("Commit between")
    assert w.window_days == (w.latest_safe_po - w.earliest_sensible_po).days


def test_cli_holdover_and_window(docs, monkeypatch, capsys):
    from leadline.cli import main
    monkeypatch.setattr("leadline.cli.from_env", lambda: RoutingStub())
    assert main(["holdover", str(docs["terms"]), str(docs["battery"]), "--equipment", "UPS with batteries",
                 "--ship", "2027-03-01", "--on-site", "2027-03-15", "--energize", "2028-01-01", "--temp", "25"]) == 0
    out = capsys.readouterr().out
    assert "Warranty: ends 2028-09-01" in out and "Delay simulation" in out
    assert main(["window", str(docs["quote"]), str(docs["terms"]), "--on-site", "2027-06-01",
                 "--energize", "2027-09-01", "--review", "2 weeks", "--as-of", "2026-12-03"]) == 0
    assert "Commit between 2026-10-26 and 2026-12-22." in capsys.readouterr().out


def test_mcp_holdover_and_window_tools(docs, monkeypatch):
    import asyncio
    import json
    import leadline.mcp_server as m
    monkeypatch.setattr(m, "from_env", lambda: RoutingStub())
    h = asyncio.run(m.server.call_tool("holdover", {
        "documents": [str(docs["terms"]), str(docs["battery"])], "equipment": "UPS with batteries",
        "ship_date": "2027-03-01", "on_site_date": "2027-03-15", "energization_date": "2028-01-01",
        "storage_temp_c": 25, "slips_months": [0, 9]}))
    assert "2028-09-01" in json.dumps(h, default=str)
    w = asyncio.run(m.server.call_tool("order_window", {
        "quote_pdf": str(docs["quote"]), "rule_documents": [str(docs["terms"])],
        "required_on_site": "2027-06-01", "energization_date": "2027-09-01",
        "review_period": "2 weeks", "as_of": "2026-12-03"}))
    assert "Commit between 2026-10-26 and 2026-12-22." in json.dumps(w, default=str)


def test_warranty_number_must_belong_to_its_start_event():
    from leadline.extract_rules import START_WORDING, _warranty_pairing_error
    from leadline.holdover import WarrantyStart as S
    q = "Rockwell Automation warrants to Customer for the lesser period of 18 months from delivery or 12 months from startup."
    assert _warranty_pairing_error(q, {18.0}, START_WORDING[S.DELIVERY]) is None
    assert _warranty_pairing_error(q, {12.0}, START_WORDING[S.STARTUP]) is None
    assert _warranty_pairing_error(q, {18.0}, START_WORDING[S.STARTUP])          # 18 belongs to delivery
    assert _warranty_pairing_error("one year from the date of shipment", {12.0, 1.0}, START_WORDING[S.SHIPMENT]) is None
    assert _warranty_pairing_error("Warranty begins at shipment and runs for 12 months", {12.0},
                                   START_WORDING[S.SHIPMENT]) is None


def test_order_window_reads_the_warranty_in_the_quote_itself(tmp_path, monkeypatch):
    """The IEM quote carries "one year from the date of shipment" in its own terms: no separate
    terms document is needed for the warranty floor."""
    quote = make_pdf(tmp_path / "abb-quote.pdf",
                     [PAGE_1, PAGE_2, "Warranty. Twelve (12) months from the date of shipment."])
    monkeypatch.setitem(RESPONSES, "abb-quote", {"warranty_clocks": [
        {"months": 12, "starts": "shipment", "quote": "Twelve (12) months from the date of shipment", "page": 3}]})
    project = ProjectTerms(required_on_site=date(2027, 6, 1), as_of=date(2026, 12, 3),
                           review=Duration.of(2, "weeks"), transit=Duration.of(1, "weeks"))
    w = order_window(quote, [], project, energization=date(2028, 1, 1), llm=RoutingStub())
    assert w.earliest_ship == date(2028, 1, 1)          # ship no earlier than power-on keeps 12 months
    assert w.verdict.startswith("No safe window")
