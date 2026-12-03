"""MCP server: lets Kaya's Amber (or any MCP client) call Leadline's specialists.

Run:  leadline-mcp            (stdio, for Claude Desktop / MCP clients)
      leadline-mcp --http     (streamable HTTP on port 8000)

Configure the model with LEADLINE_PROVIDER / LEADLINE_MODEL (see leadline/llm.py).
"""

from __future__ import annotations

import sys
from datetime import date

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from leadline import __version__
from leadline.agent import analyze_holdover, analyze_quote, order_window, parse_duration
from leadline.holdover import HoldoverItem, Rates, StorageConditions
from leadline.llm import from_env
from leadline.quote_clock import ProjectTerms

server = _Server(
    "leadline",
    version=__version__,
    instructions=(
        "Leadline specialists for long-lead data center equipment. quote_clock reads a vendor quote PDF and "
        "returns the latest safe purchase order date with the exact clause behind every term. holdover reads "
        "manuals and warranty terms and returns what waiting for energization costs, with a delay simulation. "
        "order_window combines both into the dates between which to commit. Results include "
        "a confidence score and a handoff block: when handoff.required is true, show the reasons and the drafted "
        "vendor question to a person instead of acting on the dates."
    ),
)


@server.tool()
def quote_clock(
    quote_pdf: str,
    required_on_site: str,
    review_period: str,
    transit: str = "1 week",
    resubmittal_rounds: int = 0,
    resubmittal_turnaround: str = "2 weeks",
    planned_po: str | None = None,
    as_of: str | None = None,
    item: str | None = None,
) -> dict:
    """Latest safe purchase order date for one item in a vendor quote.

    Args:
        quote_pdf: Path to the vendor quote PDF.
        required_on_site: Date the equipment must be on site, YYYY-MM-DD.
        review_period: Spec submittal review period per round, e.g. "10 working days" or "14 days".
        transit: Ready-to-ship to on-site, e.g. "1 week". Ignored if the quote's lead time includes delivery.
        resubmittal_rounds: Expected rounds of rejected-and-resubmitted drawings.
        resubmittal_turnaround: Vendor's time to revise drawings per round.
        planned_po: Date procurement plans to issue the PO, YYYY-MM-DD. Defaults to today.
        as_of: Analysis date, YYYY-MM-DD. Defaults to today.
        item: Which item to analyse when the quote covers several, e.g. "switchgear".
    """
    project = ProjectTerms(
        required_on_site=date.fromisoformat(required_on_site),
        as_of=date.fromisoformat(as_of) if as_of else date.today(),
        planned_po=date.fromisoformat(planned_po) if planned_po else None,
        review=parse_duration(review_period),
        resubmittal_rounds=resubmittal_rounds,
        resubmittal_turnaround=parse_duration(resubmittal_turnaround) if resubmittal_rounds else None,
        transit=parse_duration(transit),
    )
    return analyze_quote(quote_pdf, project, from_env(), item_hint=item).model_dump(mode="json")


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


@server.tool()
def holdover(
    documents: list[str],
    equipment: str,
    ship_date: str,
    on_site_date: str,
    energization_date: str,
    storage_temp_c: float,
    storage_max_humidity_pct: float | None = None,
    climate_controlled: bool = True,
    manufacture_date: str | None = None,
    refresh_charge_usd: float | None = None,
    battery_strings: int = 1,
    storage_usd_per_month: float | None = None,
    checkup_usd: float | None = None,
    slips_months: list[int] | None = None,
    tag: str = "item",
) -> dict:
    """What it costs when purchased equipment waits for energization, and what a slip changes.

    Args:
        documents: Paths to the item's manuals and warranty terms (PDF).
        equipment: Item name, e.g. "UPS with VRLA batteries".
        ship_date / on_site_date / energization_date: YYYY-MM-DD.
        storage_temp_c: Average storage temperature in C (sets the battery refresh interval).
        storage_max_humidity_pct: Highest relative humidity in storage, if known.
        climate_controlled: Whether storage is climate controlled.
        manufacture_date: Battery manufacture date, if known (shelf life runs from it).
        refresh_charge_usd, battery_strings, storage_usd_per_month, checkup_usd: Rates you know.
            Leave out what you don't know; that exposure is reported as unpriced, never estimated.
        slips_months: Energization slips to simulate, default 0,1,2,3,4,6,9,12.
        tag: Equipment tag.
    """
    item = HoldoverItem(
        tag=tag, equipment=equipment, ship_date=_d(ship_date), on_site_date=_d(on_site_date),
        energization_date=_d(energization_date), manufacture_date=_d(manufacture_date),
        storage=StorageConditions(avg_temp_c=storage_temp_c, max_humidity_pct=storage_max_humidity_pct,
                                  climate_controlled=climate_controlled),
        rates=Rates(refresh_charge_usd=refresh_charge_usd, battery_strings=battery_strings,
                    storage_usd_per_month=storage_usd_per_month, checkup_usd=checkup_usd),
    )
    slips = slips_months if slips_months is not None else [0, 1, 2, 3, 4, 6, 9, 12]
    return analyze_holdover(documents, item, from_env(), slips_months=slips).model_dump(mode="json")


@server.tool(name="order_window")
def order_window_tool(
    quote_pdf: str,
    rule_documents: list[str],
    required_on_site: str,
    energization_date: str,
    review_period: str,
    transit: str = "1 week",
    resubmittal_rounds: int = 0,
    resubmittal_turnaround: str = "2 weeks",
    as_of: str | None = None,
    item: str | None = None,
    min_warranty_months: int = 12,
) -> dict:
    """The dates between which to place the purchase order for one item.

    Latest: Quote Clock's latest safe PO date (worst case). Earliest: ordering before it could make the
    equipment ready so early that waiting burns warranty or triggers storage work.

    Args:
        quote_pdf: Vendor quote PDF.
        rule_documents: Manuals and warranty terms (PDF) for the item.
        required_on_site / energization_date: YYYY-MM-DD.
        review_period: Spec submittal review per round, e.g. "10 working days".
        transit, resubmittal_rounds, resubmittal_turnaround: As for quote_clock.
        as_of: Analysis date, default today.
        item: Which item, if the quote covers several.
        min_warranty_months: Warranty to keep after energization.
    """
    project = ProjectTerms(
        required_on_site=_d(required_on_site), as_of=_d(as_of) or date.today(),
        review=parse_duration(review_period), resubmittal_rounds=resubmittal_rounds,
        resubmittal_turnaround=parse_duration(resubmittal_turnaround) if resubmittal_rounds else None,
        transit=parse_duration(transit),
    )
    return order_window(quote_pdf, rule_documents, project, _d(energization_date), from_env(), item_hint=item,
                        min_warranty_months=min_warranty_months).model_dump(mode="json")


def main() -> None:
    server.run("streamable-http" if "--http" in sys.argv else "stdio")


if __name__ == "__main__":
    main()
