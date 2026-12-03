"""The evaluation harness itself: gold answers verify, scoring is right, the no-verifier baseline is honest."""

import copy

import pytest

from leadline.evaluate import (
    Case,
    ReplayLLM,
    attacks_for,
    available,
    evaluate_raw,
    facts,
    gold_facts,
    load_cases,
    run_case,
    score,
    summarize_attacks,
)
from leadline.pdf_reader import load_document

CASES, MISSING = available(load_cases())
needs_docs = pytest.mark.skipif(not CASES, reason="run scripts/fetch_docs.py to download the documents")


def test_gold_files_load():
    cases = load_cases()
    assert len(cases) >= 6
    assert {c.kind for c in cases} == {"quote", "rules"}


@needs_docs
@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_every_gold_quote_verifies_against_the_pdf(case):
    doc = load_document(case.path)
    res = run_case(case, doc, ReplayLLM(case.answer))
    assert not res.rejected, res.rejected
    assert gold_facts(case, doc)


@needs_docs
def test_corrupted_claims_are_stopped_and_correct_ones_kept():
    attacks = []
    for c in CASES:
        attacks += attacks_for(c, load_document(c.path))
    failures = [(a.case, a.claim, a.kind) for a in attacks if not a.ok]
    assert not failures
    summary = summarize_attacks(attacks)
    assert summary["invented_quote"]["total"] >= 20 and summary["wrong_number"]["total"] >= 20


def test_score_counts_wrong_missed_and_unstated():
    case = Case(name="t", doc="x", kind="quote", answer={}, not_stated=["assumed_review"])
    gold = {"lead_time": "34-34 weeks", "trigger": "order_acceptance"}
    got = {"lead_time": "28-28 weeks", "assumed_review": "6-6 weeks", "extra": "x"}
    s = score(got, gold, case)
    assert (s.correct, s.wrong, s.missed) == (0, 2, 1)
    assert s.extra_items == ["extra=x"]


@needs_docs
def test_baseline_without_verifier_lets_the_column_mixup_through():
    """Replays the real Gemini mistake on the Palo Alto table: 28 weeks (initial shipment column)
    claimed as release-to-manufacture and 6 weeks (approval drawings) claimed as review time."""
    case = next((c for c in CASES if c.name == "palo-alto-iem-switchboard.quote"), None)
    if case is None:
        pytest.skip("Palo Alto quote not downloaded")
    doc = load_document(case.path)
    raw = copy.deepcopy(case.answer)
    del raw["drawings_after_po"]
    row = "UL 891 SWBD 6 28 34 1-3"
    raw["rtm_after_approval"] = {"low": 28, "high": 28, "unit": "weeks", "quote": row, "page": 3}
    raw["assumed_review"] = {"low": 6, "high": 6, "unit": "weeks", "quote": row, "page": 3}
    r = evaluate_raw(case, doc, raw)
    assert r.unverified.wrong == 2          # a plain extractor outputs both wrong values
    assert r.verified.wrong == 0            # Leadline outputs neither
    assert r.verified.missed == 1           # and hands drawings_after_po to a person
    assert r.citations["exact"] == r.citations["claims"]   # every quote was real: the numbers were not


def test_facts_skip_equipment_name():
    from leadline.extract_quote import ExtractedField, QuoteExtraction
    q = QuoteExtraction(doc_id="d", doc_sha256="x", accepted=[ExtractedField(name="equipment", value="SWBD")])
    assert facts(q) == {}


@needs_docs
def test_recorded_gemini_audit_column_mixup_is_stopped():
    """Live run, gemini-3.5-flash-lite, 2026-12-03: in the row "+40 / +104  3  1.5" the model took 1.5
    (OCV audit interval) as the storage time. The quote is real; the column is wrong."""
    case = next((c for c in CASES if c.name == "enersys-opzv-hybrid-guide.rules"), None)
    if case is None:
        pytest.skip("hybrid guide not downloaded")
    raw = {"battery_refresh": [{"max_temp_c": 40, "interval": {"low": 1.5, "high": 1.5, "unit": "months"},
                                "quote": "+40 / +104 3 1.5", "page": 2}]}
    r = evaluate_raw(case, load_document(case.path), raw)
    assert r.unverified.wrong == 1 and r.verified.wrong == 0


def test_also_accept_counts_other_stated_values_as_correct():
    case = Case(name="t", doc="x", kind="quote", answer={}, also_accept={"lead_time": ["50-52 weeks"]})
    s = score({"lead_time": "50-52 weeks"}, {"lead_time": "52-52 weeks"}, case)
    assert (s.correct, s.wrong) == (1, 0)


@needs_docs
def test_broken_glyphs_are_repaired_before_the_model_sees_them():
    case = next((c for c in CASES if c.name == "blaine-eaton-vfi-switch.quote"), None)
    if case is None:
        pytest.skip("Blaine quote not downloaded")
    text = load_document(case.path).page(3).text
    assert "lead-times are based on current factory loading" in text and "Ɵ" not in text
