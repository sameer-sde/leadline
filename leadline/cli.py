"""Command line: run a specialist on a document and print the answer.

    leadline quote data/docs/quote/vero-beach-abb-switchgear.pdf \\
        --on-site 2027-06-01 --review "10 working days" --rounds 1 --transit "1 week"

Add --json for the full machine-readable result (the same JSON the MCP tool returns).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from leadline.agent import QuoteAnalysis, analyze_quote, parse_duration
from leadline.llm import LLMError, from_env
from leadline.quote_clock import ProjectTerms


def _print_quote(a: QuoteAnalysis) -> None:
    r = a.result
    print(f"\n{a.document}  (model: {a.run['model']}, {'offline' if a.run['offline'] else 'cloud'}, "
          f"{a.run['latency_s']}s, cost {a.run['cost_usd'] if a.run['cost_usd'] is not None else 'n/a'} USD)")
    if r:
        print(f"  {r.equipment} ({r.vendor})")
        print(f"  Status:          {r.status.value.upper()}")
        if r.latest_safe_po:
            print(f"  Latest safe PO:  {r.latest_safe_po}   slack {r.slack_days} days")
            print(f"  If ordered on {r.reference_date}: arrives {r.arrival_best} to {r.arrival_worst}")
        for s in r.worst_case_timeline:
            print(f"    {s.start} -> {s.end}  {s.duration:>16}  {s.name}")
        for w in r.warnings:
            print(f"  ! {w}")
    print(f"\n  Evidence (confidence {a.confidence}):")
    for e in a.evidence:
        print(f"    [{e.status}] {e.field} = {e.value}  (p.{e.page}) \"{e.quote}\"")
    for x in a.rejected:
        print(f"    [rejected] {x.field} = {x.value}: {x.reason}")
    if a.handoff.required:
        print("\n  HANDOFF TO A PERSON")
        for reason in a.handoff.reasons:
            print(f"    - {reason}")
        if a.handoff.vendor_question:
            print(f"    Ask the vendor: {a.handoff.vendor_question}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="leadline", description="Procurement timing specialists")
    sub = p.add_subparsers(dest="command", required=True)

    q = sub.add_parser("quote", help="Quote Clock: latest safe PO date from a vendor quote PDF")
    q.add_argument("pdf")
    q.add_argument("--on-site", required=True, help="required on site, YYYY-MM-DD")
    q.add_argument("--review", required=True, help='spec review period per round, e.g. "10 working days"')
    q.add_argument("--rounds", type=int, default=0, help="expected resubmittal rounds")
    q.add_argument("--turnaround", default="2 weeks", help="vendor revision time per round")
    q.add_argument("--transit", default="1 week")
    q.add_argument("--planned-po", help="YYYY-MM-DD; default today")
    q.add_argument("--as-of", help="analysis date, YYYY-MM-DD; default today")
    q.add_argument("--item", help="item to analyse if the quote has several")
    q.add_argument("--json", action="store_true", help="print the full JSON result")

    a = p.parse_args(argv)
    project = ProjectTerms(
        required_on_site=date.fromisoformat(a.on_site),
        as_of=date.fromisoformat(a.as_of) if a.as_of else date.today(),
        planned_po=date.fromisoformat(a.planned_po) if a.planned_po else None,
        review=parse_duration(a.review),
        resubmittal_rounds=a.rounds,
        resubmittal_turnaround=parse_duration(a.turnaround) if a.rounds else None,
        transit=parse_duration(a.transit),
    )
    try:
        analysis = analyze_quote(a.pdf, project, from_env(), item_hint=a.item)
    except LLMError as err:
        print(f"model error: {err}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(analysis.model_dump(mode="json"), indent=2))
    else:
        _print_quote(analysis)
    return 0


if __name__ == "__main__":
    sys.exit(main())
