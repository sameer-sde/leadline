"""Leadline specialists end to end: documents in, verified answers out.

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
from leadline.extract_rules import ExtractedRules, extract_rules, merge_rules
from leadline.holdover import (
    DelayRow, HoldoverItem, HoldoverResult, earliest_sensible_ship, run_holdover, simulate_delay,
)
from leadline.llm import LLM, Usage
from leadline.pdf_reader import load_document
from leadline.quote_clock import (
    ClockTrigger, ProjectTerms, QuoteClockResult, QuoteTerms, Status, earliest_sensible_order, run_quote_clock,
)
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
    terms: QuoteTerms | None = None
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
        if t.trigger is ClockTrigger.ORDER_ACCEPTANCE and t.acceptance_after_po is None:
            asks.append("how long after receipt of the purchase order the contract start date is usually set")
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
                "lead_time_ends", "acceptance_after_po"}
    crit_conf = [e.confidence for e in evidence if e.field in critical]
    confidence = min(crit_conf) if crit_conf else 0.0
    if ex.terms is None or (result and result.status is Status.NEEDS_INPUT):
        confidence = 0.0
    elif ex.terms.trigger is ClockTrigger.UNKNOWN or ex.missing or (result and result.needs_human_review):
        confidence = min(confidence, 0.5)

    reasons = list(ex.missing)
    reasons += [f"rejected {r.field}: {r.reason}" for r in rejected if r.field in critical]
    if result:
        reasons += result.missing_inputs
        if result.needs_human_review and ex.terms.trigger is ClockTrigger.UNKNOWN:
            reasons.append("the quote does not say what starts the lead time")
        if result.needs_human_review and ex.terms.trigger is ClockTrigger.ORDER_ACCEPTANCE:
            reasons.append("the lead time starts at order acceptance, but the quote doesn't say when that happens")
    required = confidence < HANDOFF_CONFIDENCE or bool(result and result.needs_human_review) or result is None
    handoff = Handoff(required=required, reasons=reasons, vendor_question=_vendor_question(ex) if required else None)

    run = _run_info(ex.usage)

    return QuoteAnalysis(document=doc.doc_id, document_sha256=doc.sha256, terms=ex.terms, result=result,
                         evidence=evidence,
                         rejected=rejected, confidence=round(confidence, 2), handoff=handoff, run=run)


# --- Holdover -----------------------------------------------------------------



class RuleEvidenceView(BaseModel):
    field: str
    value: str
    document: str
    page: int
    quote: str
    status: str
    confidence: float


class HoldoverAnalysis(BaseModel):
    specialist: str = "holdover"
    documents: list[str]
    result: HoldoverResult
    delay_simulation: list[DelayRow]
    evidence: list[RuleEvidenceView]
    rejected: list[RejectedView]
    conflicts: list[str]
    confidence: float
    handoff: Handoff
    run: dict


def _run_info(usage: Usage | None) -> dict:
    return {"model": usage.model if usage else None, "provider": usage.provider if usage else None,
            "offline": usage.local if usage else None,
            "input_tokens": usage.input_tokens if usage else 0, "output_tokens": usage.output_tokens if usage else 0,
            "latency_s": round(usage.latency_s, 3) if usage else 0.0,
            "cost_usd": usage.cost_usd if usage else 0.0, "analyzed_on": date.today().isoformat()}


def extract_rules_from(paths: list[str | Path], llm: LLM, item_hint: str | None = None) -> ExtractedRules:
    return merge_rules([extract_rules(load_document(p), llm, item_hint=item_hint) for p in paths])


def analyze_holdover(document_paths: list[str | Path], item: HoldoverItem, llm: LLM,
                     slips_months: list[int] = (0, 1, 2, 3, 4, 6, 9, 12),
                     rules: ExtractedRules | None = None) -> HoldoverAnalysis:
    rules = rules or extract_rules_from(document_paths, llm, item_hint=item.equipment)
    item = item.model_copy(update={"warranty": rules.warranty, "rules": rules.rules})
    result = run_holdover(item)
    delays = simulate_delay(item, list(slips_months))

    evidence = [RuleEvidenceView(field=e.field, value=e.value, document=e.evidence.doc_id, page=e.evidence.page,
                                 quote=e.evidence.quote, status=e.evidence.status.value,
                                 confidence=e.evidence.confidence) for e in rules.evidence]
    rejected = [RejectedView(field=r.field, value=r.value, reason=r.reason) for r in rules.rejected]

    confidence = min((e.confidence for e in evidence), default=0.0)
    reasons = list(rules.conflicts)
    if rules.warranty is None:
        reasons.append("no verified warranty terms: warranty exposure not assessed")
        confidence = min(confidence, 0.5)
    if not rules.rules.battery_refresh and "batter" in item.equipment.lower() + " ".join(
            e.field for e in evidence):
        reasons.append("equipment has batteries but no verified refresh-charge rule")
        confidence = min(confidence, 0.5)
    if result.needs_human_review:
        reasons += result.condition_violations
    if rules.conflicts:
        confidence = min(confidence, 0.6)
    required = confidence < HANDOFF_CONFIDENCE or result.needs_human_review or bool(rules.conflicts)
    return HoldoverAnalysis(
        documents=[Path(p).stem for p in document_paths], result=result, delay_simulation=delays,
        evidence=evidence, rejected=rejected, conflicts=rules.conflicts, confidence=round(confidence, 2),
        handoff=Handoff(required=required, reasons=reasons), run=_run_info(rules.usage),
    )


# --- Order window: both specialists together -------------------------------

class OrderWindow(BaseModel):
    specialist: str = "order_window"
    equipment: str
    earliest_sensible_po: date | None
    latest_safe_po: date | None
    window_days: int | None
    verdict: str
    earliest_ship: date | None
    earliest_ship_reasons: list[str]
    quote: QuoteAnalysis
    rules_evidence: list[RuleEvidenceView]
    conflicts: list[str]
    handoff: Handoff


def order_window(quote_pdf: str | Path, rule_docs: list[str | Path], project: ProjectTerms,
                 energization: date, llm: LLM, item_hint: str | None = None,
                 min_warranty_months: int = 12) -> OrderWindow:
    """When to commit: no later than Quote Clock's latest safe PO, no earlier than the date that
    would make the equipment arrive early enough to burn warranty or trigger storage work."""
    qa = analyze_quote(quote_pdf, project, llm, item_hint=item_hint)
    # The quote's own terms often carry the warranty clock ("one year from the date of shipment"),
    # so it is always read for rules too, alongside any manuals given.
    paths = [Path(quote_pdf)] + [Path(d) for d in rule_docs if Path(d).resolve() != Path(quote_pdf).resolve()]
    rules = extract_rules_from(paths, llm, item_hint=item_hint)
    floor = earliest_sensible_ship(rules.warranty, rules.rules, energization, project.transit, min_warranty_months)

    latest = qa.result.latest_safe_po if qa.result else None
    earliest = None
    if floor.earliest_ship and qa.terms and latest:
        earliest = earliest_sensible_order(qa.terms, project, floor.earliest_ship)

    if latest is None:
        verdict = "No latest safe PO date: the quote is missing verified terms (see handoff)."
    elif earliest is None:
        verdict = f"Order by {latest}. No warranty or storage rule limits ordering earlier."
    elif earliest <= latest:
        verdict = f"Commit between {earliest} and {latest}."
    else:
        verdict = (f"No safe window: ordering by {latest} (to arrive in time) means the equipment can be ready "
                   f"before {floor.earliest_ship}. Negotiate hold-at-factory, deferred shipment or warranty start "
                   "at commissioning.")
    window_days = (latest - earliest).days if earliest and latest else None
    reasons = qa.handoff.reasons + list(rules.conflicts)
    return OrderWindow(
        equipment=qa.result.equipment if qa.result else (item_hint or "equipment"),
        earliest_sensible_po=earliest, latest_safe_po=latest, window_days=window_days, verdict=verdict,
        earliest_ship=floor.earliest_ship, earliest_ship_reasons=floor.reasons, quote=qa,
        rules_evidence=[RuleEvidenceView(field=e.field, value=e.value, document=e.evidence.doc_id,
                                         page=e.evidence.page, quote=e.evidence.quote, status=e.evidence.status.value,
                                         confidence=e.evidence.confidence) for e in rules.evidence],
        conflicts=rules.conflicts,
        handoff=Handoff(required=qa.handoff.required or bool(rules.conflicts), reasons=reasons,
                        vendor_question=qa.handoff.vendor_question),
    )
