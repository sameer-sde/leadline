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
from leadline.agent import analyze_quote, parse_duration
from leadline.llm import from_env
from leadline.quote_clock import ProjectTerms

server = _Server(
    "leadline",
    version=__version__,
    instructions=(
        "Leadline specialists for long-lead data center equipment. quote_clock reads a vendor quote PDF and "
        "returns the latest safe purchase order date with the exact clause behind every term. Results include "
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


def main() -> None:
    server.run("streamable-http" if "--http" in sys.argv else "stdio")


if __name__ == "__main__":
    main()
