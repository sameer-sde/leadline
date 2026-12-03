"""Holdover extraction: manuals and terms of sale -> verified storage rules and warranty clocks.

Manuals run to 100+ pages, so we first pick the pages that talk about storage,
batteries and warranty (keyword scoring), then ask the model for rules with a
quote and page for each, then verify every rule in code exactly as for quotes.

Several documents usually apply to one item (switchgear manual, battery
manual, terms of sale). `merge_rules` combines them and, where two documents
disagree, keeps the stricter rule and flags the conflict for a person.
"""

from __future__ import annotations

import dataclasses
import re

from pydantic import BaseModel

from leadline.citations import normalize
from leadline.evidence import _NUMBER_WORDS, Evidence, check_evidence, coerce_page, coerce_quote
from leadline.extract_quote import _duration
from leadline.llm import LLM, LLMError, Usage
from leadline.pdf_reader import Document
from leadline.workdays import Unit
from leadline.holdover import (
    InspectionThreshold, PeriodicTask, RefreshBand, StorageRules, WarrantyClock, WarrantyRule, WarrantyStart,
    WarrantyTerms,
)

MAX_PROMPT_CHARS = 45_000
KEYWORDS = {
    "storage": 3, "stored": 3, "store": 2, "warranty": 4, "recharge": 4, "refresh": 4, "charge": 1,
    "humidity": 3, "heater": 3, "condensation": 2, "shelf life": 4, "months": 2, "inspect": 1,
    "temperature": 1, "°c": 1, "whichever": 4, "shipment": 2, "start-up": 2, "startup": 2,
    "commissioning": 2, "installation": 1, "open circuit": 2, "desiccant": 2,
}
START_WORDING = {
    WarrantyStart.SHIPMENT: [r"ship"],
    WarrantyStart.DELIVERY: [r"deliver"],
    WarrantyStart.INSTALLATION: [r"install"],
    WarrantyStart.STARTUP: [r"start.?up", r"commission", r"energi[sz]"],
    WarrantyStart.SALE: [r"sale", r"invoice", r"purchase"],
}
RULE_WORDING = {WarrantyRule.FIRST: [r"first", r"earlier", r"earliest", r"sooner", r"lesser", r"shorter"],
                WarrantyRule.LATER: [r"later", r"\blast\b", r"latest", r"greater", r"longer"]}

SYSTEM_PROMPT = """You extract equipment storage rules and warranty terms from manufacturer documents.
Return ONE JSON object. Use only what the document states; never infer or guess.
Every item must include "quote" (the exact sentence or table row, copied character for character)
and "page" (the number from the === PAGE n === marker). Use null or [] when the document is silent.

Fields:
- warranty_clocks: [{"months": number, "starts": "shipment"|"delivery"|"installation"|"startup"|"sale", "quote", "page"}]
  e.g. "12 months after installation or 18 months after shipment" gives two clocks.
- warranty_rule: {"value": "first" or "later", "quote", "page"} for "whichever occurs first/later".
- battery_refresh: [{"max_temp_c": number, "interval": {"low", "high", "unit"}, "quote", "page"}]
  one entry per temperature row: how often stored batteries must be refresh/recharged at up to that temperature.
- min_temp_c, max_temp_c, max_humidity_pct: {"value": number, "quote", "page"} for storage limits.
- space_heaters: {"required": true, "watts_per_section": number or null, "quote", "page"}
- inspection_thresholds: [{"after": {"low", "high", "unit"}, "action": text, "quote", "page"}]
  actions required once equipment has been stored longer than a duration.
- periodic_tasks: [{"every": {"low", "high", "unit"}, "action": text, "quote", "page"}]
  tasks repeated at a fixed interval during storage.
Units: "days", "working_days", "weeks" or "months". Always fill both "low" and "high" (equal if one value).
"page" is a number. Return each rule once, even if the document repeats it.
"""


class RuleEvidence(BaseModel):
    field: str
    value: str
    evidence: Evidence


class RejectedRule(BaseModel):
    field: str
    value: str
    reason: str


class ExtractedRules(BaseModel):
    doc_id: str
    rules: StorageRules = StorageRules()
    warranty: WarrantyTerms | None = None
    evidence: list[RuleEvidence] = []
    rejected: list[RejectedRule] = []
    conflicts: list[str] = []
    usage: Usage | None = None


def select_pages(doc: Document, budget: int = MAX_PROMPT_CHARS) -> list[int]:
    """Page numbers most likely to hold storage/warranty rules, in reading order, within a char budget."""
    scored = []
    for p in doc.pages:
        t = p.text.lower()
        score = sum(w * t.count(k) for k, w in KEYWORDS.items())
        if score:
            scored.append((score, p.number, len(p.text)))
    chosen, size = [], 0
    for score, number, length in sorted(scored, reverse=True):
        if size + length > budget:
            continue
        chosen.append(number)
        size += length
    return sorted(chosen)


def build_prompt(doc: Document, item_hint: str | None) -> str:
    pages = select_pages(doc)
    body = "\n".join(f"=== PAGE {n} ===\n{doc.page(n).text.strip()}" for n in pages)
    focus = f"Equipment: {item_hint}.\n" if item_hint else ""
    return f"{focus}Document: {doc.doc_id} (pages shown are those mentioning storage, batteries or warranty)\n{body}"


def _numbers(*xs: float | None) -> list[float]:
    return [abs(float(x)) for x in xs if x is not None]


def _raw_numbers(raw: dict) -> list[float]:
    """The numbers as the model read them from the document (before years become months)."""
    vals = [raw.get("low"), raw.get("high"), raw.get("value")]
    return sorted({abs(float(v)) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)})


# Frequencies written as words ("once a year", "twice a year", "quarterly") carry no digits.
FREQUENCY_WORDS = {
    12: r"\b(once (a|per|every) year|annual(ly)?|yearly|every year)\b",
    6: r"\b(twice (a|per) year|semi-?annual(ly)?|every six months)\b",
    3: r"\b(quarterly|every three months)\b",
    1: r"\b(monthly|once (a|per) month|every month)\b",
}


# A bare "12 months" can belong to any rule; a recurring task must also read as recurring,
# and a threshold as being about time in storage.
RECURRING_WORDING = [r"\bevery\b", r"\beach\b", r"\bonce\b", r"\btwice\b", r"\bper (year|month|week)\b",
                     r"annual", r"yearly", r"monthly", r"quarterly", r"weekly", r"periodic", r"\bintervals?\b",
                     r"\bregular"]
THRESHOLD_WORDING = [r"stor", r"\bbeyond\b", r"\bbetween\b", r"(more|longer) than", r"\bexceed", r"\bafter\b",
                     r"\bover\b", r"\bup to\b"]


_NUM_TOKEN = re.compile(r"\d+(?:\.\d+)?|\b(?:" + "|".join(_NUMBER_WORDS) + r")\b")


def _warranty_pairing_error(quote: str, values: set[float], starts: list[str]) -> str | None:
    """In "18 months from delivery or 12 months from startup", each start event belongs to the number
    just before it (or, if none, the one just after). The claimed number must own the claimed event."""
    text = normalize(quote)
    tokens = [(m.start(), m.end(), float(_NUMBER_WORDS.get(m.group(), 0) or m.group()))
              for m in _NUM_TOKEN.finditer(text)]
    if not tokens:
        return None
    owners = []
    for pattern in starts:
        for m in re.finditer(pattern, text):
            before = [t for t in tokens if t[1] <= m.start()]
            owner = before[-1] if before else next(t for t in tokens if t[0] >= m.end())
            # "twelve (12) months": the same value written twice counts as one number.
            owners.append(owner[2])
    if owners and not values & set(owners):
        return (f"in this quote the {'/'.join(starts)} event goes with "
                f"{', '.join(f'{v:g}' for v in sorted(set(owners)))}, not {', '.join(f'{v:g}' for v in sorted(values))}")
    return None


def _refresh_column_error(quote: str, temp_c: float, interval: float) -> str | None:
    """Storage tables list temperature, then storage time, then other columns (e.g. "+40 / +104  3  1.5",
    where 1.5 is the OCV audit interval). In a bare table row the interval must be the first value after
    the temperature; in prose it must sit next to a time unit ("3 months at 104°F")."""
    text = normalize(quote)
    if re.search(rf"(?<![\d.]){interval:g}\s*(months?|mo\b|weeks?|days?|years?)", text):
        return None
    temps = {round(temp_c, 1), round(temp_c * 9 / 5 + 32, 1)}
    seq = [float(m) for m in re.findall(r"\d+(?:\.\d+)?", text)]
    rest = [n for n in seq if round(n, 1) not in temps]
    if rest and rest[0] != interval:
        return (f"in this table row {interval:g} is not in the storage-time column "
                f"(the value after the temperature is {rest[0]:g})")
    return None


def _period_check(raw: dict, d) -> tuple[list[float], list[str]]:
    """Numbers and wording that must support a periodic interval."""
    quote = str(coerce_quote(raw.get("quote")) or "").lower()
    months = d.high if d.unit == Unit.MONTHS else None
    pattern = FREQUENCY_WORDS.get(int(months)) if months is not None and months == int(months) else None
    if pattern and re.search(pattern, quote) and not re.search(rf"\b{int(months)}\b", quote):
        return [], [pattern]
    return _raw_numbers(raw["every"]), RECURRING_WORDING


def _ev(doc: Document, item: dict, nums=(), words=(), allow_context: bool = False) -> Evidence | str:
    quote, page = coerce_quote(item.get("quote")), coerce_page(item.get("page"))
    if quote is None or page is None:
        return "missing quote or page"
    ev = check_evidence(doc, page, quote, must_contain_numbers=list(nums), must_match_any=list(words),
                        allow_context=allow_context)
    return ev if ev.accepted else (ev.detail or ev.status.value)


def _as_list(v) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def extract_rules(doc: Document, llm: LLM, item_hint: str | None = None) -> ExtractedRules:
    prompt = build_prompt(doc, item_hint)
    out = ExtractedRules(doc_id=doc.doc_id)
    if not prompt.strip() or "=== PAGE" not in prompt:
        return out
    try:
        raw, usage = llm.complete_json(SYSTEM_PROMPT, prompt)
    except LLMError:
        raw, usage = llm.complete_json(SYSTEM_PROMPT, prompt + "\n\nReturn valid JSON only.")
    out.usage = usage

    def keep(field: str, value: str, result: Evidence | str) -> bool:
        if isinstance(result, Evidence):
            out.evidence.append(RuleEvidence(field=field, value=value, evidence=result))
            return True
        out.rejected.append(RejectedRule(field=field, value=value, reason=result))
        return False

    def safe(field: str, item, fn):
        try:
            fn(item)
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            out.rejected.append(RejectedRule(field=field, value=str(item)[:120], reason=f"malformed: {err}"))

    clocks: list[WarrantyClock] = []

    def clock(c):
        wc = WarrantyClock(months=int(c["months"]), starts=WarrantyStart(c["starts"]))
        if wc in clocks:
            return  # the same clause repeated (e.g. once per site in a multi-site quote)
        # "one year from shipment" states 12 months as 1 year: accept either form.
        quote_text = str(coerce_quote(c.get("quote")) or "").lower()
        nums = [wc.months // 12] if wc.months % 12 == 0 and "year" in quote_text else [wc.months]
        result = _ev(doc, c, nums=nums, words=START_WORDING[wc.starts])
        if isinstance(result, Evidence):
            result = _warranty_pairing_error(result.quote, {float(wc.months), *map(float, nums)},
                                             START_WORDING[wc.starts]) or result
        if keep("warranty_clock", f"{wc.months} months after {wc.starts.value}", result):
            clocks.append(wc)

    for c in _as_list(raw.get("warranty_clocks")):
        safe("warranty_clock", c, clock)

    rule = WarrantyRule.FIRST
    if isinstance(raw.get("warranty_rule"), dict):
        def wrule(r):
            nonlocal rule
            v = WarrantyRule(r["value"])
            if keep("warranty_rule", f"whichever {v.value}", _ev(doc, r, words=RULE_WORDING[v])):
                rule = v
        safe("warranty_rule", raw["warranty_rule"], wrule)
    elif len(clocks) > 1:
        out.conflicts.append("Several warranty clocks but no 'whichever first/later' wording verified; "
                             "assumed whichever occurs first (the stricter reading).")
    if clocks:
        out.warranty = WarrantyTerms(clocks=clocks, rule=rule)

    rules = out.rules

    def band(b):
        d = _duration(b["interval"])
        rb = RefreshBand(max_temp_c=float(b["max_temp_c"]), interval=d)
        if rb in rules.battery_refresh:
            return
        result = _ev(doc, b, nums=_numbers(rb.max_temp_c) + _raw_numbers(b["interval"]))
        if isinstance(result, Evidence):
            col = _refresh_column_error(result.quote, rb.max_temp_c, max(_raw_numbers(b["interval"])))
            result = col or result
        if keep("battery_refresh", f"every {d.describe()} at up to {rb.max_temp_c:g} C", result):
            rules.battery_refresh.append(rb)

    for b in _as_list(raw.get("battery_refresh")):
        safe("battery_refresh", b, band)

    for name in ("min_temp_c", "max_temp_c", "max_humidity_pct"):
        item = raw.get(name)
        if isinstance(item, dict):
            def scalar(i, name=name):
                v = float(i["value"])
                if keep(name, f"{v:g}", _ev(doc, i, nums=_numbers(v))):
                    setattr(rules, name, v)
            safe(name, item, scalar)

    if isinstance(raw.get("space_heaters"), dict):
        def heaters(h):
            watts = h.get("watts_per_section")
            # "A minimum of 200 watts of heat per section" sits under a paragraph about heaters.
            words = [r"heater", r"watts? of heat"]
            if keep("space_heaters", "required" + (f", {watts} W per section" if watts else ""),
                    _ev(doc, h, nums=_numbers(watts), words=words, allow_context=True)):
                rules.space_heaters_required = bool(h.get("required", True))
                rules.heater_watts_per_section = float(watts) if watts is not None else None
        safe("space_heaters", raw["space_heaters"], heaters)

    def threshold(t):
        d = _duration(t["after"])
        it = InspectionThreshold(stored_longer_than=d, action=str(t["action"]).strip())
        if any(x.stored_longer_than == d for x in rules.inspection_thresholds):
            return
        if keep("inspection_threshold", f"after {d.describe()}: {it.action}",
                _ev(doc, t, nums=_raw_numbers(t["after"]), words=THRESHOLD_WORDING, allow_context=True)):
            rules.inspection_thresholds.append(it)

    for t in _as_list(raw.get("inspection_thresholds")):
        safe("inspection_threshold", t, threshold)

    def periodic(p):
        d = _duration(p["every"])
        pt = PeriodicTask(every=d, action=str(p["action"]).strip())
        if pt in rules.periodic_tasks:
            return
        if keep("periodic_task", f"every {d.describe()}: {pt.action}", _ev(doc, p, *_period_check(p, d))):
            rules.periodic_tasks.append(pt)

    for p in _as_list(raw.get("periodic_tasks")):
        safe("periodic_task", p, periodic)

    # A bare repeat with no citation adds nothing once the same kind of rule is verified.
    verified = {e.field for e in out.evidence}
    out.rejected = [r for r in out.rejected
                    if not (r.reason == "missing quote or page" and r.field in verified)]
    return out


def merge_rules(parts: list[ExtractedRules]) -> ExtractedRules:
    """Combine several documents' rules; on disagreement keep the stricter rule and flag it."""
    merged = ExtractedRules(doc_id="+".join(p.doc_id for p in parts))
    r = merged.rules
    for p in parts:
        merged.evidence += p.evidence
        merged.rejected += p.rejected
        merged.conflicts += p.conflicts
        if p.usage:
            if merged.usage is None:
                merged.usage = dataclasses.replace(p.usage)
            else:
                merged.usage.add(p.usage)

    def strict(name: str, pick):
        vals = [(getattr(p.rules, name), p.doc_id) for p in parts if getattr(p.rules, name) is not None]
        if not vals:
            return
        chosen = pick(v for v, _ in vals)
        if len({v for v, _ in vals}) > 1:
            merged.conflicts.append(f"{name} differs across documents ({', '.join(f'{v:g} in {d}' for v, d in vals)}); "
                                    f"using the stricter {chosen:g}.")
        setattr(r, name, chosen)

    strict("max_temp_c", min)
    strict("min_temp_c", max)
    strict("max_humidity_pct", min)

    # Refresh bands: for each temperature keep the shortest interval.
    by_temp: dict[float, list[tuple[RefreshBand, str]]] = {}
    for p in parts:
        for b in p.rules.battery_refresh:
            by_temp.setdefault(b.max_temp_c, []).append((b, p.doc_id))
    for temp, items in sorted(by_temp.items()):
        def days(b: RefreshBand) -> float:
            return {"days": 1, "working_days": 1.4, "weeks": 7, "months": 30.44}[b.interval.unit.value] * b.interval.low
        best = min(items, key=lambda x: days(x[0]))
        if len({days(b) for b, _ in items}) > 1:
            merged.conflicts.append(f"Battery refresh interval at {temp:g} C differs across documents; "
                                    f"using the shorter {best[0].interval.describe()} from {best[1]}.")
        r.battery_refresh.append(best[0])

    for p in parts:
        r.space_heaters_required |= p.rules.space_heaters_required
        if p.rules.heater_watts_per_section:
            r.heater_watts_per_section = max(r.heater_watts_per_section or 0, p.rules.heater_watts_per_section)
        r.inspection_thresholds += [t for t in p.rules.inspection_thresholds
                                    if all(x.stored_longer_than != t.stored_longer_than for x in r.inspection_thresholds)]
        r.periodic_tasks += [t for t in p.rules.periodic_tasks if t not in r.periodic_tasks]

    warranties = [(p.warranty, p.doc_id) for p in parts if p.warranty]
    if warranties:
        if len(warranties) > 1:
            merged.conflicts.append("Warranty terms found in several documents (" +
                                    ", ".join(d for _, d in warranties) +
                                    "); combined all clocks as 'whichever occurs first'. Confirm which terms "
                                    "apply to this purchase order.")
            merged.warranty = WarrantyTerms(clocks=[c for w, _ in warranties for c in w.clocks],
                                            rule=WarrantyRule.FIRST)
        else:
            merged.warranty = warranties[0][0]
    return merged
