"""The Quote Clock specialist end to end: PDF in, verified answer out.

    document -> model extracts terms with quotes -> code verifies every quote
             -> deterministic date engine -> answer + evidence + handoff

The result is plain JSON so Amber (or any agent) can call it over MCP.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from pydantic import BaseModel

from leadline.extract_quote import QuoteExtraction, extract_quote
from leadline.llm import LLM, Usage
from leadline.pdf_reader import load_document
from leadline.quote_clock import ClockTrigger, ProjectTerms, QuoteClockResult, Status, run_quote_clock
from leadline.workdays import Duration, Unit

HANDOFF_CONFIDENCE = 0.7


class EvidenceView(BaseModel):
    field: str
    value: str
    page: int
    quote: str
    status: str
    confidence: float


class RejectedView(BaseModel):
    field: str
    value: str
    reason: str


class Handoff(BaseModel):
    required: bool
    reasons: list[str] = []
    vendor_question: str | None = None


class QuoteAnalysis(BaseModel):
    specialist: str = "quote_clock"
    document: str
    document_sha256: str
    result: QuoteClockResult | None
    evidence: list[EvidenceView]
    rejected: list[RejectedView]
    confidence: float
    handoff: Handoff
    run: dict


def parse_duration(text: str) -> Duration:
    """'12-14 weeks', '12 to 14 weeks', '10 working days', '1 week' -> Duration."""
    t = text.strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:-|to|–)?\s*(\d+(?:\.\d+)?)?\s*([a-z_ ]+)", t)
    if not m:
        raise ValueError(f"can't read duration {text!r}; use e.g. '10 working days' or '12-14 weeks'")
    low = float(m.group(1))
    high = float(m.group(2)) if m.group(2) else low
    unit = m.group(3).strip().replace(" ", "_")
    unit = {"day": "days", "week": "weeks", "month": "months", "working_day": "working_days",
            "business_days": "working_days", "business_day": "working_days"}.get(unit, unit)
    return Duration(low=low, high=high, unit=Unit(unit))


def _show(value: object) -> str:
    if isinstance(value, Duration):
        return value.describe()
    if isinstance(value, (ClockTrigger,)) or hasattr(value, "value"):
        return str(getattr(value, "value", value))
    return str(value)


def _vendor_question(ex: QuoteExtraction) -> str | None:
    t = ex.terms
    asks = []
    if t is None:
        asks.append("the lead time for this item and the event that starts it")
    else:
        if t.trigger is ClockTrigger.UNKNOWN:
            asks.append(f"what starts the quoted lead time of {t.lead_time.describe()}: receipt of the purchase "
                        "order, return of approved drawings, or release to manufacture")
        if t.trigger in (ClockTrigger.APPROVED_DRAWINGS, ClockTrigger.RELEASE_TO_MANUFACTURE) \
                and t.drawings_after_po is None:
            asks.append("how long after the purchase order you will submit approval drawings")
        if any(m.startswith("lead_time_ends") for m in ex.missing):
            asks.append("whether the lead time ends when the equipment is ready to ship or when it is delivered to site")
    if not asks:
        return None
    return "Could you please confirm " + "; and ".join(asks) + "?"


def analyze_quote(pdf_path: str | Path, project: ProjectTerms, llm: LLM, item_hint: str | None = None,
                  equipment: str | None = None, vendor: str | None = None) -> QuoteAnalysis:
    doc = load_document(pdf_path)
    ex = extract_quote(doc, llm, item_hint=item_hint, equipment=equipment, vendor=vendor)
    result = run_quote_clock(ex.terms, project) if ex.terms else None

    evidence = [EvidenceView(field=f.name, value=_show(f.value), page=f.evidence.page, quote=f.evidence.quote,
                             status=f.evidence.status.value, confidence=f.evidence.confidence)
                for f in ex.accepted]
    rejected = [RejectedView(field=f.name, value=_show(f.value), reason=f.error) for f in ex.rejected]

    # Overall confidence is the weakest link among the fields the dates depend on.
    critical = {"trigger", "lead_time", "drawings_after_po", "rtm_after_approval", "deposit_after_po",
                "lead_time_ends"}
    crit_conf = [e.confidence for e in evidence if e.field in critical]
    confidence = min(crit_conf) if crit_conf else 0.0
    if ex.terms is None or (result and result.status is Status.NEEDS_INPUT):
        confidence = 0.0
    elif ex.terms.trigger is ClockTrigger.UNKNOWN or ex.missing:
        confidence = min(confidence, 0.5)

    reasons = list(ex.missing)
    reasons += [f"rejected {r.field}: {r.reason}" for r in rejected if r.field in critical]
    if result:
        reasons += result.missing_inputs
        if result.needs_human_review and ex.terms.trigger is ClockTrigger.UNKNOWN:
            reasons.append("the quote does not say what starts the lead time")
    required = confidence < HANDOFF_CONFIDENCE or bool(result and result.needs_human_review) or result is None
    handoff = Handoff(required=required, reasons=reasons, vendor_question=_vendor_question(ex) if required else None)

    usage: Usage | None = ex.usage
    run = {"model": usage.model if usage else None, "provider": usage.provider if usage else None,
           "offline": usage.local if usage else None,
           "input_tokens": usage.input_tokens if usage else 0, "output_tokens": usage.output_tokens if usage else 0,
           "latency_s": round(usage.latency_s, 3) if usage else 0.0,
           "cost_usd": usage.cost_usd if usage else 0.0, "analyzed_on": date.today().isoformat()}

    return QuoteAnalysis(document=doc.doc_id, document_sha256=doc.sha256, result=result, evidence=evidence,
                         rejected=rejected, confidence=round(confidence, 2), handoff=handoff, run=run)
