"""Quote Clock extraction: vendor quote PDF -> verified QuoteTerms.

The model reads the quote and proposes each term together with the exact
sentence it came from and the page number. Code then checks every term
(see evidence.py). Terms that fail are dropped and listed as rejected, so
the date engine sees only what the document actually says; whatever is
missing is reported by Quote Clock as needing input or human review.
"""

from __future__ import annotations

import re
from datetime import date

from pydantic import BaseModel

from leadline.citations import normalize
from leadline.evidence import Evidence, check_evidence, coerce_page, coerce_quote
from leadline.llm import LLM, LLMError, Usage
from leadline.pdf_reader import Document
from leadline.quote_clock import ClockTrigger, LeadTimeEnd, QuoteTerms
from leadline.workdays import Duration, Unit

MAX_PROMPT_CHARS = 60_000

TRIGGER_WORDING = {
    ClockTrigger.PURCHASE_ORDER: [r"\baro\b", r"receipt of (the |a |your )?(purchase )?order", r"order entry",
                                  r"from (the )?(date of )?(purchase )?order", r"order acceptance",
                                  r"acceptance of order", r"\bpo\b", r"\baao\b"],
    ClockTrigger.ORDER_ACCEPTANCE: [r"contract start", r"order acceptance", r"acceptance of (the )?order",
                                    r"accept(ed|s)? (the |your )?(purchase )?order"],
    # The clock must run *from* approval ("after return of approved drawings"), not merely mention it.
    ClockTrigger.APPROVED_DRAWINGS: [r"\b(after|from|upon|following)\b.{0,40}\bapprov", r"receipt of approv",
                                     r"\barad\b", r"approv\w* drawings? (are |is )?(returned|received)"],
    ClockTrigger.RELEASE_TO_MANUFACTURE: [r"release (to|for) (manufactur|production|fabricat)", r"\brtm\b"],
    ClockTrigger.DEPOSIT: [r"deposit", r"down ?payment", r"advance payment"],
}
END_WORDING = {
    LeadTimeEnd.DELIVERED: [r"deliver", r"on ?site", r"to (the )?(job ?)?site", r"\bdap\b", r"\bddp\b"],
    LeadTimeEnd.READY_TO_SHIP: [r"ship", r"ready", r"ex.?works", r"\bfob\b", r"dispatch"],
}
FACTORY_LOADING_WORDING = [r"factory load", r"shop load", r"subject to change", r"manufacturing slot", r"backlog",
                           r"production schedule", r"factory schedule"]
APPROVAL_EXCLUDED_WORDING = [r"contingent (up)?on (the )?(customer|owner|buyer)?.{0,20}approval",
                             r"subject to (the )?(customer|owner|buyer) approval",
                             r"(customer|owner|buyer) (drawing )?approval (time|in the timeframe)",
                             r"does not include .{0,30}approval", r"excluding .{0,30}approval"]
# What a duration must be called, in the quote or the heading above it (a table column header).
DURATION_WORDING = {
    "lead_time": [r"lead.?time", r"\baro\b", r"ship", r"deliver", r"weeks? (after|from)", r"ready"],
    # Stacked table headers come out interleaved ("approval initial total lead units per drawings"),
    # so allow a few words between "approval" and "drawings".
    "drawings_after_po": [r"approval drawing", r"approval\b.{0,40}\bdrawings", r"drawings? (will be )?(submitted|issued|provided)",
                          r"submittal drawing", r"shop drawing", r"drawings? for approval"],
    "rtm_after_approval": [r"release (to|for) manufactur", r"\brtm\b", r"release (to|for) (production|fabricat)"],
    "deposit_after_po": [r"deposit", r"down ?payment", r"advance payment"],
    "assumed_review": [r"approval time", r"(review|approval) period", r"approv\w* within", r"review\w* within",
                       r"return(ed)? (of )?(approved )?drawings within", r"(customer|owner|buyer) review time"],
    "acceptance_after_po": [r"accept", r"contract start"],
}
DURATION_FIELDS = ["lead_time", "drawings_after_po", "rtm_after_approval", "deposit_after_po", "assumed_review",
                   "acceptance_after_po"]

SYSTEM_PROMPT = """You extract procurement terms from vendor quotations for construction equipment.
Return ONE JSON object. Use only what the document states. Never infer, compute or guess a value.
Every field you return must include "quote": the exact sentence or table row from the document,
copied character for character, and "page": the page number shown in the === PAGE n === marker.
If the document does not state a field, set it to null.

Fields:
- equipment: {"value": item name, "quote", "page"}
- vendor: {"value": company that issued the quote, "quote", "page"}
- trigger: what starts the quoted lead time. {"value": one of "purchase_order" (ARO, after receipt of order),
  "order_acceptance" (after the vendor accepts the order / an agreed contract start date),
  "approved_drawings" (after return of approved drawings), "release_to_manufacture", "deposit", "quote", "page"}
  If the document says lead times are based on a contract start date or order acceptance, use "order_acceptance".
- lead_time: time from the trigger until the equipment is ready to ship or delivered.
  {"low": number, "high": number, "unit": "days"|"working_days"|"weeks"|"months", "quote", "page"}
  For a single value set low = high. For "up to N" set low = high = N.
  Lead-time tables: read every column header. "Total lead time" is lead_time; an "Approval drawings" column
  is drawings_after_po. Only fill assumed_review or rtm_after_approval when a header or sentence names them.
  For a table row, quote the row itself.
- lead_time_ends: {"value": "ready_to_ship" or "delivered", "quote", "page"}
- drawings_after_po: when the vendor submits approval drawings after the order. Same shape as lead_time.
- rtm_after_approval: time from approved drawings to release to manufacture. Same shape as lead_time.
- deposit_after_po: time allowed to pay a deposit after the order. Same shape as lead_time.
- acceptance_after_po: time from the PO to the vendor's order acceptance / contract start. Same shape as lead_time.
- approval_excluded: {"value": true, "quote", "page"} if the quoted lead time is contingent on customer
  approval of drawings (approval time not included); otherwise null.
- assumed_review: customer approval time the quote assumes. Same shape as lead_time.
- valid_until: date the quoted price expires, only if written as a date. {"value": "YYYY-MM-DD", "quote", "page"}
- subject_to_factory_loading: {"value": true, "quote", "page"} if the lead time depends on factory loading,
  slots or backlog; otherwise null.
"""


class ExtractedField(BaseModel):
    name: str
    value: object
    evidence: Evidence | None = None
    error: str = ""


class QuoteExtraction(BaseModel):
    doc_id: str
    doc_sha256: str
    accepted: list[ExtractedField] = []
    rejected: list[ExtractedField] = []
    terms: QuoteTerms | None = None
    missing: list[str] = []
    usage: Usage | None = None
    model_config = {"arbitrary_types_allowed": True}

    def field(self, name: str) -> ExtractedField | None:
        return next((f for f in self.accepted if f.name == name), None)


def build_prompt(doc: Document, item_hint: str | None) -> str:
    parts, size = [], 0
    for p in doc.pages:
        chunk = f"=== PAGE {p.number} ===\n{p.text.strip()}\n"
        if size + len(chunk) > MAX_PROMPT_CHARS:
            parts.append(f"=== document truncated after page {p.number - 1} ===")
            break
        parts.append(chunk)
        size += len(chunk)
    focus = (f"The quote may cover several items. Extract terms for the item matching: {item_hint}.\n"
             if item_hint else "If the quote covers several items, extract terms for the main long-lead item.\n")
    return focus + "\n".join(parts)


_UNIT_ALIASES = {
    "day": "days", "calendar days": "days", "calendar_days": "days",
    "working day": "working_days", "working days": "working_days", "business days": "working_days",
    "business_days": "working_days", "workdays": "working_days",
    "week": "weeks", "wks": "weeks", "wk": "weeks", "month": "months",
}
_MONTHS_PER = {"year": 12, "years": 12, "yr": 12, "yrs": 12}


def _duration(raw: dict) -> Duration:
    """Model durations: {"low", "high", "unit"}; one end may be missing; years become months."""
    low, high = raw.get("low"), raw.get("high")
    if low is None and high is None and raw.get("value") is not None:
        low = high = raw["value"]
    low = float(high if low is None else low)
    high = float(low if high is None else high)
    unit = str(raw["unit"]).strip().lower()
    if unit in _MONTHS_PER:
        return Duration(low=low * 12, high=high * 12, unit=Unit.MONTHS)
    return Duration(low=low, high=high, unit=Unit(_UNIT_ALIASES.get(unit, unit)))


def _date_numbers(d: date) -> list[float]:
    return [float(d.year), float(d.day)]


def _check(doc: Document, name: str, raw: dict) -> ExtractedField:
    """Validate one raw field from the model and attach checked evidence."""
    quote, page = coerce_quote(raw.get("quote")), coerce_page(raw.get("page"))
    if quote is None or page is None:
        return ExtractedField(name=name, value=raw.get("value"), error="missing quote or page")

    try:
        if name in DURATION_FIELDS:
            value = _duration(raw)
            nums = [value.low, value.high]
            ev = check_evidence(doc, page, quote, must_contain_numbers=nums,
                                must_match_any=DURATION_WORDING[name], allow_context=True)
        elif name == "trigger":
            value = ClockTrigger(raw["value"])
            ev = check_evidence(doc, page, quote, must_match_any=TRIGGER_WORDING.get(value, []))
        elif name == "lead_time_ends":
            value = LeadTimeEnd(raw["value"])
            ev = check_evidence(doc, page, quote, must_match_any=END_WORDING[value], allow_context=True)
        elif name == "valid_until":
            value = date.fromisoformat(raw["value"])
            ev = check_evidence(doc, page, quote, must_contain_numbers=_date_numbers(value))
        elif name == "subject_to_factory_loading":
            value = bool(raw.get("value", True))
            ev = check_evidence(doc, page, quote, must_match_any=FACTORY_LOADING_WORDING)
        elif name == "approval_excluded":
            value = bool(raw.get("value", True))
            ev = check_evidence(doc, page, quote, must_match_any=APPROVAL_EXCLUDED_WORDING)
        elif name in ("equipment", "vendor"):
            value = str(raw["value"]).strip()
            words = [re.escape(w) for w in normalize(value).split() if len(w) > 2]
            ev = check_evidence(doc, page, quote, must_match_any=words if name == "vendor" else [])
        else:
            return ExtractedField(name=name, value=raw, error="unknown field")
    except (KeyError, TypeError, ValueError) as err:
        return ExtractedField(name=name, value=raw.get("value"), error=f"malformed value: {err}")

    return ExtractedField(name=name, value=value, evidence=ev,
                          error="" if ev.accepted else ev.detail or ev.status.value)


def extract_quote(doc: Document, llm: LLM, item_hint: str | None = None,
                  equipment: str | None = None, vendor: str | None = None) -> QuoteExtraction:
    """Run the model on `doc`, verify every field, and build QuoteTerms from what survives."""
    prompt = build_prompt(doc, item_hint)
    try:
        raw, usage = llm.complete_json(SYSTEM_PROMPT, prompt)
    except LLMError:
        # One retry: small local models occasionally emit broken JSON.
        raw, usage = llm.complete_json(SYSTEM_PROMPT, prompt + "\n\nReturn valid JSON only.")

    out = QuoteExtraction(doc_id=doc.doc_id, doc_sha256=doc.sha256, usage=usage)
    for name, value in raw.items():
        if value is None:
            continue
        if not isinstance(value, dict):
            out.rejected.append(ExtractedField(name=name, value=value, error="expected an object"))
            continue
        f = _check(doc, name, value)
        (out.accepted if f.evidence and f.evidence.accepted else out.rejected).append(f)

    got = {f.name: f.value for f in out.accepted}
    if "lead_time" not in got:
        out.missing.append("lead_time: no verified lead time in this quote")
        return out

    out.terms = QuoteTerms(
        equipment=equipment or got.get("equipment") or item_hint or "equipment",
        vendor=vendor or got.get("vendor") or "unknown vendor",
        trigger=got.get("trigger", ClockTrigger.UNKNOWN),
        lead_time=got["lead_time"],
        lead_time_ends=got.get("lead_time_ends", LeadTimeEnd.READY_TO_SHIP),
        drawings_after_po=got.get("drawings_after_po"),
        rtm_after_approval=got.get("rtm_after_approval"),
        deposit_after_po=got.get("deposit_after_po"),
        acceptance_after_po=got.get("acceptance_after_po"),
        approval_excluded=bool(got.get("approval_excluded", False)),
        assumed_review=got.get("assumed_review"),
        valid_until=got.get("valid_until"),
        subject_to_factory_loading=bool(got.get("subject_to_factory_loading", False)),
    )
    if "lead_time_ends" not in got:
        out.missing.append("lead_time_ends: quote doesn't say if lead time ends at shipment or delivery; "
                           "assumed ready to ship (transit added)")
    return out
