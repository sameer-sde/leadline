from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from leadline.quote_clock import (
    ClockTrigger, LeadTimeEnd, ProjectTerms, QuoteTerms, Status, run_quote_clock,
)
from leadline.workdays import Duration, WorkCalendar, add_months


# --- calendar -----------------------------------------------------------------

def test_working_days_skip_weekends_and_holidays():
    cal = WorkCalendar(holidays=frozenset({date(2026, 12, 25)}))
    # Thu Dec 24 + 1 working day: Fri 25 is a holiday, so Mon Dec 28.
    assert cal.add_working_days(date(2026, 12, 24), 1) == date(2026, 12, 28)
    # Backwards over a weekend: Mon Dec 7 - 1 = Fri Dec 4.
    assert cal.add_working_days(date(2026, 12, 7), -1) == date(2026, 12, 4)


def test_months_clamp_to_month_end():
    assert add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert add_months(date(2026, 11, 30), 3) == date(2027, 2, 28)


def test_reversed_range_is_rejected():
    with pytest.raises(ValidationError):
        Duration.between(14, 12, "weeks")


# --- quote clock --------------------------------------------------------------

def vero_style_quote(**overrides) -> QuoteTerms:
    """Shape of the public ABB quote: drawings 4-6 wks after PO, ship 12-14 wks after approval."""
    fields = dict(
        equipment="15 kV switchgear", vendor="ABB",
        trigger=ClockTrigger.APPROVED_DRAWINGS,
        drawings_after_po=Duration.between(4, 6, "weeks"),
        lead_time=Duration.between(12, 14, "weeks"),
        assumed_review=Duration.of(2, "weeks"),
    )
    return QuoteTerms(**(fields | overrides))


def project(**overrides) -> ProjectTerms:
    fields = dict(
        required_on_site=date(2027, 6, 1),
        as_of=date(2026, 11, 30),
        review=Duration.of(2, "weeks"),
        transit=Duration.of(1, "weeks"),
    )
    return ProjectTerms(**(fields | overrides))


def test_latest_safe_po_hand_checked():
    # Worst case: 6 + 2 + 14 + 1 = 23 weeks = 161 days before Tue 2027-06-01 = Tue 2026-12-22.
    r = run_quote_clock(vero_style_quote(), project())
    assert r.latest_safe_po == date(2026, 12, 22)
    assert r.status is Status.ON_TRACK
    assert r.slack_days == 22
    assert [s.name for s in r.worst_case_timeline] == [
        "Vendor prepares approval drawings", "Engineer reviews drawings",
        "Manufacture until ready to ship", "Transit to site",
    ]
    assert r.worst_case_timeline[-1].end == date(2027, 6, 1)


def test_ordering_at_po_alone_would_be_wrong():
    # The same 14 weeks counted from the PO instead of from approved drawings gives a later,
    # unsafe date. This is the mistake Quote Clock exists to catch.
    from_po = run_quote_clock(vero_style_quote(trigger=ClockTrigger.PURCHASE_ORDER), project())
    from_drawings = run_quote_clock(vero_style_quote(), project())
    assert from_po.latest_safe_po - from_drawings.latest_safe_po == timedelta(weeks=8)


def test_answer_is_tight_with_working_days_and_resubmittal():
    p = project(review=Duration.of(10, "working_days"), resubmittal_rounds=1,
                resubmittal_turnaround=Duration.of(10, "working_days"),
                calendar=WorkCalendar(holidays=frozenset({date(2027, 1, 1)})))
    r = run_quote_clock(vero_style_quote(), p)
    cal = p.calendar
    # The worst case finishes on or before the deadline...
    assert r.worst_case_timeline[-1].end <= p.required_on_site
    # ...and ordering one working day later would not.
    later = run_quote_clock(vero_style_quote(),
                            p.model_copy(update={"planned_po": cal.add_working_days(r.latest_safe_po, 1)}))
    assert later.arrival_worst > p.required_on_site
    assert later.status is Status.LATE
    assert cal.is_working_day(r.latest_safe_po)
    assert sum("round 1 of 1" in s.name for s in r.worst_case_timeline) == 2


def test_late_and_at_risk():
    late = run_quote_clock(vero_style_quote(), project(as_of=date(2027, 1, 15)))
    assert late.status is Status.LATE and late.slack_days < 0
    at_risk = run_quote_clock(vero_style_quote(), project(as_of=date(2026, 12, 15)))
    assert at_risk.status is Status.AT_RISK


def test_delivered_lead_time_needs_no_transit():
    q = vero_style_quote(trigger=ClockTrigger.PURCHASE_ORDER, lead_time=Duration.of(60, "weeks"),
                         lead_time_ends=LeadTimeEnd.DELIVERED)
    r = run_quote_clock(q, project(required_on_site=date(2027, 12, 1), transit=None))
    expected = date(2027, 12, 1) - timedelta(weeks=60)  # Wed 2026-10-06 is a working day
    assert r.latest_safe_po == expected
    assert r.status is Status.LATE  # already past it on 2026-11-30


def test_unknown_trigger_assumes_conservative_case_and_asks_a_human():
    r = run_quote_clock(vero_style_quote(trigger=ClockTrigger.UNKNOWN), project())
    assert r.needs_human_review
    assert r.latest_safe_po == date(2026, 12, 22)  # same as the approved-drawings case
    assert any("does not say what starts" in w for w in r.warnings)


def test_missing_review_period_is_reported_not_guessed():
    r = run_quote_clock(vero_style_quote(), project(review=None))
    assert r.status is Status.NEEDS_INPUT
    assert r.latest_safe_po is None
    assert any(m.startswith("review") for m in r.missing_inputs)


def test_quote_expiry_before_latest_po_is_flagged():
    # Latest safe PO is 2026-12-22, but the price only holds until 2026-12-10.
    r = run_quote_clock(vero_style_quote(valid_until=date(2026, 12, 10)), project())
    assert any("valid only until 2026-12-10" in w for w in r.warnings)


def test_expired_quote_is_flagged():
    r = run_quote_clock(vero_style_quote(valid_until=date(2026, 11, 1)), project())
    assert any("expired on 2026-11-01" in w for w in r.warnings)


def test_spec_review_slower_than_quote_assumes_is_flagged():
    q = vero_style_quote(subject_to_factory_loading=True)
    p = project(review=Duration.of(10, "working_days"), resubmittal_rounds=1,
                resubmittal_turnaround=Duration.of(2, "weeks"))
    text = " ".join(run_quote_clock(q, p).warnings)
    assert "factory loading" in text
    assert "assumes drawing approval within 2 weeks" in text
    assert "x 2 round(s)" in text


def test_release_to_manufacture_adds_its_stage():
    q = vero_style_quote(trigger=ClockTrigger.RELEASE_TO_MANUFACTURE,
                         rtm_after_approval=Duration.between(3, 4, "weeks"))
    r = run_quote_clock(q, project())
    assert r.latest_safe_po == date(2026, 12, 22) - timedelta(weeks=4)


def test_order_acceptance_with_approval_excluded():
    # Shape of the public IEM quote: "34 weeks ARO", lead times based on an agreed contract start
    # date, and contingent on customer approval (time not stated).
    q = QuoteTerms(equipment="UL 891 switchboard", vendor="IEM", trigger=ClockTrigger.ORDER_ACCEPTANCE,
                   lead_time=Duration.of(34, "weeks"), approval_excluded=True)
    p = project(review=Duration.of(10, "working_days"), resubmittal_rounds=1,
                resubmittal_turnaround=Duration.of(2, "weeks"))
    r = run_quote_clock(q, p)
    names = [s.name for s in r.worst_case_timeline]
    assert names[:3] == ["Engineer reviews drawings (not in quoted lead time) (round 1 of 2)",
                         "Engineer reviews drawings (not in quoted lead time) (round 2 of 2)",
                         "Vendor revises drawings (not in quoted lead time) (round 1 of 1)"]
    assert r.needs_human_review                      # acceptance time unknown
    text = " ".join(r.warnings)
    assert "contract start date" in text and "contingent on customer approval" in text


def test_order_acceptance_time_is_added_when_known():
    q = QuoteTerms(equipment="x", vendor="y", trigger=ClockTrigger.ORDER_ACCEPTANCE,
                   lead_time=Duration.of(20, "weeks"), acceptance_after_po=Duration.of(2, "weeks"))
    r = run_quote_clock(q, project())
    assert r.worst_case_timeline[0].name == "Vendor accepts order (contract start)"
    assert not r.needs_human_review
