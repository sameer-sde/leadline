#!/usr/bin/env python3
"""Run Quote Clock on a case shaped like the public City of Vero Beach ABB quote.

Quote terms (from the quote): approval drawings 4-6 weeks after PO; switchgear
ready to ship 12-14 weeks after return of approved drawings; the quote assumes
2 weeks for customer approval.

Project terms (example values): needed on site 2027-06-01; the spec allows
10 working days per review; plan for one resubmittal round; one week transit.
"""

from datetime import date

from leadline.quote_clock import ClockTrigger, ProjectTerms, QuoteTerms, run_quote_clock
from leadline.workdays import Duration

quote = QuoteTerms(
    equipment="15 kV switchgear",
    vendor="ABB",
    trigger=ClockTrigger.APPROVED_DRAWINGS,
    drawings_after_po=Duration.between(4, 6, "weeks"),
    lead_time=Duration.between(12, 14, "weeks"),
    assumed_review=Duration.of(2, "weeks"),
)
project = ProjectTerms(
    required_on_site=date(2027, 6, 1),
    as_of=date(2026, 11, 30),
    review=Duration.of(10, "working_days"),
    resubmittal_rounds=1,
    resubmittal_turnaround=Duration.of(2, "weeks"),
    transit=Duration.of(1, "weeks"),
)

r = run_quote_clock(quote, project)

print(f"{r.equipment} ({r.vendor})")
print(f"  Status:            {r.status.value.upper()}")
print(f"  Latest safe PO:    {r.latest_safe_po}")
print(f"  Slack from today:  {r.slack_days} days ({r.slack_working_days} working days)")
print(f"  If ordered today:  arrives {r.arrival_best} (best) to {r.arrival_worst} (worst)")
print("\n  Worst-case timeline from the latest safe PO:")
for s in r.worst_case_timeline:
    print(f"    {s.start} -> {s.end}  {s.duration:>18}  {s.name}")
if r.warnings:
    print("\n  Warnings:")
    for w in r.warnings:
        print(f"    - {w}")
