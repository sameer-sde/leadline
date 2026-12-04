"""Command line: run a specialist on a document and print the answer.

    leadline quote data/docs/quote/palo-alto-iem-switchboard.pdf --item switchboard \\
        --on-site 2027-06-01 --review "10 working days" --rounds 1 --transit "1 week"
    leadline holdover data/docs/warranty/*.pdf data/docs/battery/enersys-opzv-iom-amer.pdf \\
        --equipment "UPS with VRLA batteries" --ship 2027-03-01 --on-site 2027-03-15 \\
        --energize 2028-01-01 --temp 25
    leadline window QUOTE.pdf MANUALS.pdf ... --on-site 2027-06-01 --energize 2027-09-01 --review "2 weeks"

Add --json for the full machine-readable result (the same JSON the MCP tool returns).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from leadline.agent import HoldoverAnalysis, OrderWindow, QuoteAnalysis, analyze_holdover, analyze_quote, \
    order_window, parse_duration
from leadline.holdover import HoldoverItem, Rates, StorageConditions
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


def _print_holdover(a: HoldoverAnalysis) -> None:
    r = a.result
    print(f"\n{r.equipment} ({r.tag}): {r.severity.value.upper()}  "
          f"stored {r.months_in_storage} months until energization {r.energization_date}")
    if r.warranty:
        w = r.warranty
        state = "LAPSES before energization" if w.lapses_before_energization else \
            f"{w.months_covered_after_energization} months left after energization"
        print(f"  Warranty: ends {w.expires} ({w.deciding_clock}); {state}")
    if r.refresh_charges:
        print(f"  Battery refresh charges due: {', '.join(map(str, r.refresh_charges))}")
    for t in r.thresholds_crossed:
        print(f"  Threshold: {t}")
    for v in r.condition_violations:
        print(f"  ! {v}")
    for act in r.actions:
        print(f"  Action: {act}")
    print(f"  Cost: {r.cost_usd if r.cost_usd is not None else 'unpriced'}"
          + (f"  (unpriced: {'; '.join(r.unpriced)})" if r.unpriced else ""))
    print("\n  Delay simulation:")
    print("    slip  energize     severity  warranty ends  lapses  refreshes  thresholds")
    for d in a.delay_simulation:
        print(f"    {d.slip_months:>3}m  {d.energization_date}  {d.severity.value:<8}  {d.warranty_expires}     "
              f"{'yes' if d.warranty_lapses else 'no':<6}  {d.refresh_charges:>9}  {d.thresholds_crossed:>10}")
    print(f"\n  Evidence (confidence {a.confidence}):")
    for e in a.evidence:
        print(f"    [{e.status}] {e.field}: {e.value}  ({e.document} p.{e.page}) \"{e.quote}\"")
    for x in a.rejected:
        print(f"    [rejected] {x.field}: {x.value}: {x.reason}")
    for c in a.conflicts:
        print(f"  CONFLICT: {c}")
    if a.handoff.required:
        print("  HANDOFF TO A PERSON: " + "; ".join(a.handoff.reasons))


def _print_window(w: OrderWindow) -> None:
    print(f"\n{w.equipment}: {w.verdict}")
    print(f"  Latest safe PO:      {w.latest_safe_po}")
    print(f"  Earliest sensible PO: {w.earliest_sensible_po or 'no limit found'}")
    if w.earliest_ship:
        print(f"  Earliest ship {w.earliest_ship}: {'; '.join(w.earliest_ship_reasons)}")
    for c in w.conflicts:
        print(f"  CONFLICT: {c}")
    if w.handoff.required:
        print("  HANDOFF TO A PERSON: " + "; ".join(w.handoff.reasons))
        if w.handoff.vendor_question:
            print(f"  Ask the vendor: {w.handoff.vendor_question}")


def _project(a) -> ProjectTerms:
    return ProjectTerms(
        required_on_site=date.fromisoformat(a.on_site),
        as_of=date.fromisoformat(a.as_of) if a.as_of else date.today(),
        planned_po=date.fromisoformat(a.planned_po) if getattr(a, "planned_po", None) else None,
        review=parse_duration(a.review),
        resubmittal_rounds=a.rounds,
        resubmittal_turnaround=parse_duration(a.turnaround) if a.rounds else None,
        transit=parse_duration(a.transit),
    )


def _quote_args(q) -> None:
    q.add_argument("--on-site", required=True, help="required on site, YYYY-MM-DD")
    q.add_argument("--review", required=True, help='spec review period per round, e.g. "10 working days"')
    q.add_argument("--rounds", type=int, default=0, help="expected resubmittal rounds")
    q.add_argument("--turnaround", default="2 weeks", help="vendor revision time per round")
    q.add_argument("--transit", default="1 week")
    q.add_argument("--as-of", help="analysis date, YYYY-MM-DD; default today")
    q.add_argument("--item", help="item to analyse if the quote has several")
    q.add_argument("--json", action="store_true", help="print the full JSON result")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="leadline", description="Procurement timing specialists")
    sub = p.add_subparsers(dest="command", required=True)

    q = sub.add_parser("quote", help="Quote Clock: latest safe PO date from a vendor quote PDF")
    q.add_argument("pdf")
    _quote_args(q)
    q.add_argument("--planned-po", help="YYYY-MM-DD; default today")

    h = sub.add_parser("holdover", help="Holdover: what waiting for energization costs")
    h.add_argument("docs", nargs="+", help="manuals and warranty terms (PDF)")
    h.add_argument("--equipment", required=True)
    h.add_argument("--ship", required=True, help="YYYY-MM-DD")
    h.add_argument("--on-site", required=True, help="YYYY-MM-DD")
    h.add_argument("--energize", required=True, help="YYYY-MM-DD")
    h.add_argument("--temp", type=float, required=True, help="average storage temperature, C")
    h.add_argument("--humidity", type=float, help="highest storage humidity, %%")
    h.add_argument("--refresh-usd", type=float, help="cost per battery refresh charge per string")
    h.add_argument("--strings", type=int, default=1)
    h.add_argument("--storage-usd-month", type=float)
    h.add_argument("--checkup-usd", type=float)
    h.add_argument("--json", action="store_true")

    w = sub.add_parser("window", help="Order window: the dates between which to place the PO")
    w.add_argument("quote_pdf")
    w.add_argument("docs", nargs="*", help="manuals and warranty terms (PDF)")
    w.add_argument("--energize", required=True, help="planned energization, YYYY-MM-DD")
    _quote_args(w)

    a = p.parse_args(argv)
    try:
        llm = from_env()
        if a.command == "quote":
            res = analyze_quote(a.pdf, _project(a), llm, item_hint=a.item)
            show = _print_quote
        elif a.command == "holdover":
            item = HoldoverItem(
                tag=a.equipment, equipment=a.equipment, ship_date=date.fromisoformat(a.ship),
                on_site_date=date.fromisoformat(a.on_site), energization_date=date.fromisoformat(a.energize),
                storage=StorageConditions(avg_temp_c=a.temp, max_humidity_pct=a.humidity),
                rates=Rates(refresh_charge_usd=a.refresh_usd, battery_strings=a.strings,
                            storage_usd_per_month=a.storage_usd_month, checkup_usd=a.checkup_usd),
            )
            res = analyze_holdover(a.docs, item, llm)
            show = _print_holdover
        else:
            res = order_window(a.quote_pdf, a.docs, _project(a), date.fromisoformat(a.energize), llm,
                               item_hint=a.item)
            show = _print_window
    except LLMError as err:
        print(f"model error: {err}", file=sys.stderr)
        return 2
    except FileNotFoundError as err:
        print(f"file not found: {err}. Download the documents with: python scripts/fetch_docs.py", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(res.model_dump(mode="json"), indent=2))
    else:
        show(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
