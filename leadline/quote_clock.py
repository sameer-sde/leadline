"""Quote Clock: when must the purchase order go out?

Input: what a vendor quote says (what starts the lead-time clock, how long
each stage takes) and what the project says (date needed on site, the spec's
submittal review period, expected resubmittal rounds, transit).

Output: the latest safe PO date (worst case of every range), the arrival
window if ordered on the planned date, slack, a status, and the step-by-step
timeline behind the answer. All arithmetic is deterministic; nothing here
calls a model. Missing inputs are reported, never filled with guesses.
"""

from __future__ import annotations

from datetime import date
from enum import Enum

from pydantic import BaseModel, Field

from leadline.workdays import Duration, Unit, WorkCalendar, describe_amount


class ClockTrigger(str, Enum):
    """The event that starts the vendor's quoted lead time."""

    PURCHASE_ORDER = "purchase_order"            # "weeks ARO", "after receipt of order"
    ORDER_ACCEPTANCE = "order_acceptance"        # "based on the agreed contract start date"
    APPROVED_DRAWINGS = "approved_drawings"      # "after return of approved drawings"
    RELEASE_TO_MANUFACTURE = "release_to_manufacture"
    DEPOSIT = "deposit"                          # "after receipt of down payment"
    UNKNOWN = "unknown"                          # quote doesn't say


class LeadTimeEnd(str, Enum):
    READY_TO_SHIP = "ready_to_ship"  # transit still has to be added
    DELIVERED = "delivered"          # lead time already includes delivery to site


class QuoteTerms(BaseModel):
    equipment: str
    vendor: str
    trigger: ClockTrigger
    lead_time: Duration = Field(description="From the trigger to the end point below")
    lead_time_ends: LeadTimeEnd = LeadTimeEnd.READY_TO_SHIP
    drawings_after_po: Duration | None = Field(None, description="Vendor submits approval drawings")
    rtm_after_approval: Duration | None = Field(None, description="Approved drawings -> release to manufacture")
    deposit_after_po: Duration | None = Field(None, description="Buyer's time to pay the deposit")
    acceptance_after_po: Duration | None = Field(None, description="PO -> vendor's order acceptance / contract start")
    approval_excluded: bool = Field(False, description="Quoted lead time assumes customer approval on top of it")
    assumed_review: Duration | None = Field(None, description="Customer approval time the quote assumes")
    valid_until: date | None = None
    subject_to_factory_loading: bool = False


class ProjectTerms(BaseModel):
    required_on_site: date
    as_of: date = Field(description="Today, for the analysis")
    planned_po: date | None = Field(None, description="When procurement intends to issue the PO")
    review: Duration | None = Field(None, description="Spec submittal review period, per round")
    resubmittal_rounds: int = Field(0, ge=0, description="Expected rejected-and-resubmitted rounds")
    resubmittal_turnaround: Duration | None = Field(None, description="Vendor's time to revise drawings, per round")
    transit: Duration | None = Field(None, description="Ready-to-ship -> on site")
    at_risk_working_days: int = Field(10, ge=0, description="Slack below this is AT_RISK")
    calendar: WorkCalendar = WorkCalendar()


class Status(str, Enum):
    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    LATE = "late"
    NEEDS_INPUT = "needs_input"   # can't compute without a missing value


class Step(BaseModel):
    name: str
    duration: str
    start: date
    end: date


class QuoteClockResult(BaseModel):
    equipment: str
    vendor: str
    status: Status
    latest_safe_po: date | None = None
    reference_date: date = Field(description="Planned PO date, or today if none is planned")
    slack_days: int | None = Field(None, description="Calendar days from reference date to latest safe PO")
    slack_working_days: int | None = None
    arrival_best: date | None = Field(None, description="If ordered on the reference date, all ranges at low end")
    arrival_worst: date | None = None
    worst_case_timeline: list[Step] = []
    warnings: list[str] = []
    missing_inputs: list[str] = []
    needs_human_review: bool = False


# --- internals ----------------------------------------------------------------

class _Stage(BaseModel):
    name: str
    duration: Duration
    repeat: int = 1
    numbered: bool = False  # label each repetition "(round i of n)"


def _approx_calendar_days(d: Duration, use_high: bool = True) -> float:
    v = d.high if use_high else d.low
    return {Unit.DAYS: v, Unit.WORKING_DAYS: v * 7 / 5, Unit.WEEKS: v * 7, Unit.MONTHS: v * 30.44}[d.unit]


def _build_stages(q: QuoteTerms, p: ProjectTerms) -> tuple[list[_Stage], list[str], list[str]]:
    stages: list[_Stage] = []
    missing: list[str] = []
    warnings: list[str] = []

    trigger = q.trigger
    if trigger is ClockTrigger.UNKNOWN:
        warnings.append(
            "The quote does not say what starts the lead-time clock. Assuming the conservative case "
            "(clock starts after drawings are approved); confirm with the vendor."
        )
        trigger = ClockTrigger.APPROVED_DRAWINGS

    if trigger is ClockTrigger.ORDER_ACCEPTANCE:
        if q.acceptance_after_po is None:
            warnings.append(
                "The lead time starts at the vendor's order acceptance (contract start date), not at the PO, and "
                "the quote doesn't say how long acceptance takes. Counted as zero days; confirm with the vendor.")
        else:
            stages.append(_Stage(name="Vendor accepts order (contract start)", duration=q.acceptance_after_po))

    if trigger is ClockTrigger.DEPOSIT:
        if q.deposit_after_po is None:
            missing.append("deposit_after_po: how long after the PO the deposit will be paid")
        else:
            stages.append(_Stage(name="Pay deposit", duration=q.deposit_after_po))

    if trigger in (ClockTrigger.APPROVED_DRAWINGS, ClockTrigger.RELEASE_TO_MANUFACTURE):
        if q.drawings_after_po is None:
            missing.append("drawings_after_po: when the vendor submits approval drawings")
        else:
            stages.append(_Stage(name="Vendor prepares approval drawings", duration=q.drawings_after_po))
        if p.review is None:
            missing.append("review: the spec's submittal review period (Section 01 33 00)")
        else:
            stages.append(_Stage(name="Engineer reviews drawings", duration=p.review))
            if p.resubmittal_rounds:
                if p.resubmittal_turnaround is None:
                    missing.append("resubmittal_turnaround: vendor's time to revise drawings")
                else:
                    stages.append(_Stage(name="Vendor revises drawings", duration=p.resubmittal_turnaround,
                                         repeat=p.resubmittal_rounds, numbered=True))
                stages.append(_Stage(name="Engineer reviews resubmittal", duration=p.review,
                                     repeat=p.resubmittal_rounds, numbered=True))
        if trigger is ClockTrigger.RELEASE_TO_MANUFACTURE:
            if q.rtm_after_approval is None:
                missing.append("rtm_after_approval: time from approved drawings to release to manufacture")
            else:
                stages.append(_Stage(name="Release to manufacture", duration=q.rtm_after_approval))

    if q.approval_excluded and trigger in (ClockTrigger.PURCHASE_ORDER, ClockTrigger.ORDER_ACCEPTANCE):
        # The vendor's clock pauses while the customer reviews drawings; add the spec's review time.
        if p.review is None:
            missing.append("review: the spec's submittal review period (the quote excludes approval time)")
        else:
            rounds = 1 + p.resubmittal_rounds
            stages.append(_Stage(name="Engineer reviews drawings (not in quoted lead time)", duration=p.review,
                                 repeat=rounds, numbered=rounds > 1))
            if p.resubmittal_rounds and p.resubmittal_turnaround:
                stages.append(_Stage(name="Vendor revises drawings (not in quoted lead time)",
                                     duration=p.resubmittal_turnaround, repeat=p.resubmittal_rounds, numbered=True))
            warnings.append("The quoted lead time is contingent on customer approval; the spec's review time "
                            f"({p.review.describe()} x {rounds} round(s)) is added on top.")

    end = "ready to ship" if q.lead_time_ends is LeadTimeEnd.READY_TO_SHIP else "delivered"
    stages.append(_Stage(name=f"Manufacture until {end}", duration=q.lead_time))

    if q.lead_time_ends is LeadTimeEnd.READY_TO_SHIP:
        if p.transit is None:
            missing.append("transit: time from ready-to-ship to on site")
        else:
            stages.append(_Stage(name="Transit to site", duration=p.transit))

    return stages, missing, warnings


def _run_forward(start: date, stages: list[_Stage], cal: WorkCalendar, worst: bool) -> tuple[date, list[Step]]:
    d, steps = start, []
    for s in stages:
        for i in range(s.repeat):
            amount = s.duration.high if worst else s.duration.low
            end = cal.shift(d, amount, s.duration.unit)
            label = f"{s.name} (round {i + 1} of {s.repeat})" if s.numbered or s.repeat > 1 else s.name
            steps.append(Step(name=label, duration=describe_amount(amount, s.duration.unit),
                              start=d, end=end))
            d = end
    return d, steps


def _latest_start(deadline: date, stages: list[_Stage], cal: WorkCalendar) -> date:
    """Latest working day to start so the worst case still finishes by `deadline`."""
    d = deadline
    for s in reversed(stages):
        for _ in range(s.repeat):
            d = cal.shift(d, -s.duration.high, s.duration.unit)
    d = cal.previous_working_day(d)
    # Working-day and month arithmetic isn't perfectly reversible; walk back until it fits.
    while _run_forward(d, stages, cal, worst=True)[0] > deadline:
        d = cal.previous_working_day(d.fromordinal(d.toordinal() - 1))
    return d


def _working_days_between(a: date, b: date, cal: WorkCalendar) -> int:
    """Signed count of working days from a to b (b excluded when going backwards)."""
    if a == b:
        return 0
    step = 1 if b > a else -1
    count, d = 0, a
    while d != b:
        d = d.fromordinal(d.toordinal() + step)
        if cal.is_working_day(d):
            count += step
    return count


# --- public API ---------------------------------------------------------------

def run_quote_clock(quote: QuoteTerms, project: ProjectTerms) -> QuoteClockResult:
    cal = project.calendar
    reference = project.planned_po or project.as_of
    stages, missing, warnings = _build_stages(quote, project)
    needs_review = quote.trigger is ClockTrigger.UNKNOWN or (
        quote.trigger is ClockTrigger.ORDER_ACCEPTANCE and quote.acceptance_after_po is None)

    base = dict(equipment=quote.equipment, vendor=quote.vendor, reference_date=reference)

    if missing:
        return QuoteClockResult(status=Status.NEEDS_INPUT, missing_inputs=missing, warnings=warnings,
                                needs_human_review=True, **base)

    latest = _latest_start(project.required_on_site, stages, cal)
    _, timeline = _run_forward(latest, stages, cal, worst=True)
    arrival_worst, _ = _run_forward(reference, stages, cal, worst=True)
    arrival_best, _ = _run_forward(reference, stages, cal, worst=False)

    slack_days = (latest - reference).days
    slack_wd = _working_days_between(reference, latest, cal)
    if slack_days < 0:
        status = Status.LATE
    elif slack_wd < project.at_risk_working_days:
        status = Status.AT_RISK
    else:
        status = Status.ON_TRACK

    if any(s.duration.is_range for s in stages):
        warnings.append("Ranges are planned at their worst case (high end).")
    if quote.subject_to_factory_loading:
        warnings.append("The vendor says the lead time depends on factory loading; it is not firm until "
                        "the order is acknowledged.")
    if quote.valid_until:
        if reference > quote.valid_until:
            warnings.append(f"The quote expired on {quote.valid_until}; prices and lead time must be re-confirmed.")
        elif quote.valid_until < latest:
            warnings.append(f"The quoted price is valid only until {quote.valid_until}, before the latest safe "
                            f"PO date ({latest}). Ordering later means re-quoting.")
    if quote.assumed_review and project.review and quote.trigger is not ClockTrigger.PURCHASE_ORDER:
        rounds = 1 + project.resubmittal_rounds
        spec_days = _approx_calendar_days(project.review) * rounds
        if spec_days > _approx_calendar_days(quote.assumed_review):
            warnings.append(
                f"The quote assumes drawing approval within {quote.assumed_review.describe()}, but the spec "
                f"allows {project.review.describe()} per review x {rounds} round(s). The vendor's lead time "
                "will not hold unless approval is faster."
            )

    return QuoteClockResult(
        status=status, latest_safe_po=latest, slack_days=slack_days, slack_working_days=slack_wd,
        arrival_best=arrival_best, arrival_worst=arrival_worst, worst_case_timeline=timeline,
        warnings=warnings, needs_human_review=needs_review, **base,
    )


def earliest_sensible_order(quote: QuoteTerms, project: ProjectTerms, earliest_ship: date) -> date | None:
    """Earliest PO date that, even if every stage runs at its fastest, isn't ready to ship before
    `earliest_ship`. Ordering earlier risks early arrival (storage cost, warranty burn) unless the
    vendor agrees to hold at factory. Returns None if the stages can't be built (missing inputs)."""
    stages, missing, _ = _build_stages(quote, project)
    if missing:
        return None
    stages = [s for s in stages if s.name != "Transit to site"]
    cal = project.calendar
    d = earliest_ship
    for s in reversed(stages):
        for _ in range(s.repeat):
            d = cal.shift(d, -s.duration.low, s.duration.unit)
    # Fastest path from d must not finish before earliest_ship; step forward until it doesn't.
    while _run_forward(d, stages, cal, worst=False)[0] < earliest_ship:
        d = d.fromordinal(d.toordinal() + 1)
    return d
