"""Evaluation harness: how often does Leadline give a wrong number, and how often does it stay silent?

Each case in eval/gold/ holds a hand-checked "perfect answer" for one real document, in the same
JSON shape the model returns. The gold facts are what the pipeline extracts from that answer, so the
gold set is itself checked against the PDF text (every gold quote must verify).

Two evaluations:

* live / replay: run a model on each document (or replay a recorded run from eval/runs/) and score
  the facts with and without the citation verifier. Recorded runs let anyone re-score without a key.
* adversarial: no model needed. Take each gold claim and corrupt it the way models actually fail
  (wrong number, invented quote, real-but-irrelevant quote, wrong category, wrong page) and count
  how many corruptions the verifier stops.
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import leadline.extract_quote as eq
import leadline.extract_rules as er
from leadline.citations import CitationStatus, check_citation
from leadline.evidence import (
    Evidence,
    EvidenceStatus,
    coerce_page,
    coerce_quote,
    numbers_in,
)
from leadline.extract_quote import QuoteExtraction, extract_quote
from leadline.extract_rules import ExtractedRules, extract_rules
from leadline.llm import LLM, Usage
from leadline.pdf_reader import Document, load_document
from leadline.workdays import Duration

ROOT = Path(__file__).resolve().parent.parent
GOLD_DIR = ROOT / "eval" / "gold"
RUNS_DIR = ROOT / "eval" / "runs"
DOCS_DIR = ROOT / "data" / "docs"


# --------------------------------------------------------------------------- cases

@dataclass
class Case:
    name: str
    doc: str                      # path under data/docs/
    kind: str                     # "quote" or "rules"
    answer: dict                  # perfect model answer, verified against the PDF
    item_hint: str | None = None
    not_stated: list[str] = field(default_factory=list)   # fact keys the document does NOT state
    ignore: list[str] = field(default_factory=list)       # fact keys too ambiguous to score
    also_accept: dict[str, list[str]] = field(default_factory=dict)  # other values the document also states
    note: str = ""

    @property
    def path(self) -> Path:
        return DOCS_DIR / self.doc


def load_cases(gold_dir: Path = GOLD_DIR) -> list[Case]:
    cases = []
    for p in sorted(gold_dir.glob("*.json")):
        d = json.loads(p.read_text())
        cases.append(Case(name=p.stem, doc=d["doc"], kind=d["kind"], answer=d["answer"],
                          item_hint=d.get("item_hint"), not_stated=d.get("not_stated", []),
                          ignore=d.get("ignore", []), also_accept=d.get("also_accept", {}),
                          note=d.get("note", "")))
    return cases


# --------------------------------------------------------------------------- facts

def _dur(d: Duration) -> str:
    return f"{d.low:g}-{d.high:g} {d.unit.value}"


def _scalar(v) -> str:
    if isinstance(v, Duration):
        return _dur(v)
    if hasattr(v, "value"):          # enums
        return str(v.value)
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def facts(result: QuoteExtraction | ExtractedRules) -> dict[str, str]:
    """Flatten an extraction into comparable key -> value facts."""
    out: dict[str, str] = {}
    if isinstance(result, QuoteExtraction):
        for f in result.accepted:
            if f.name == "equipment":
                continue
            out[f.name] = _scalar(f.value)
        return out

    r = result.rules
    if result.warranty:
        for c in result.warranty.clocks:
            out[f"warranty.{c.starts.value}"] = f"{c.months} months"
        if len(result.warranty.clocks) > 1:
            out["warranty.rule"] = result.warranty.rule.value
    for b in r.battery_refresh:
        out[f"refresh.{b.max_temp_c:g}C"] = _dur(b.interval)
    for name in ("min_temp_c", "max_temp_c", "max_humidity_pct"):
        if getattr(r, name) is not None:
            out[name] = _scalar(float(getattr(r, name)))
    if r.space_heaters_required:
        out["space_heaters"] = "required"
    if r.heater_watts_per_section is not None:
        out["heater_watts"] = _scalar(float(r.heater_watts_per_section))
    for t in r.inspection_thresholds:
        out[f"threshold.{_dur(t.stored_longer_than)}"] = "stated"
    for t in r.periodic_tasks:
        out[f"periodic.{_dur(t.every)}"] = "stated"
    return out


# --------------------------------------------------------------------------- running

class ReplayLLM:
    """Returns a fixed answer; used for gold answers, recorded runs and corruptions."""

    def __init__(self, raw: dict, usage: Usage | None = None):
        self.raw, self.usage = raw, usage or Usage(model="replay", provider="replay", local=True)

    def complete_json(self, system: str, user: str) -> tuple[dict, Usage]:
        return copy.deepcopy(self.raw), self.usage


def run_case(case: Case, doc: Document, llm: LLM) -> QuoteExtraction | ExtractedRules:
    if case.kind == "quote":
        return extract_quote(doc, llm, item_hint=case.item_hint)
    return extract_rules(doc, llm)


@contextlib.contextmanager
def verifier_off() -> Iterator[None]:
    """Accept every claim as-is: what a plain LLM extractor (no citation check) would output."""

    def trust(doc, page, quote, **_):
        return Evidence(doc_id=doc.doc_id, page=1, quote=str(quote or ""),
                        status=EvidenceStatus.VERIFIED, confidence=1.0)

    def trust_rule(doc, item, *a, **k):
        return trust(doc, None, item.get("quote"))

    saved = (eq.check_evidence, eq.coerce_quote, eq.coerce_page, er._ev, er._refresh_column_error,
             er._warranty_pairing_error)
    er._refresh_column_error = lambda *a: None
    er._warranty_pairing_error = lambda *a: None
    eq.check_evidence = trust
    eq.coerce_quote = lambda q: coerce_quote(q) or "(no quote)"
    eq.coerce_page = lambda p: coerce_page(p) or 1
    er._ev = trust_rule
    try:
        yield
    finally:
        (eq.check_evidence, eq.coerce_quote, eq.coerce_page, er._ev, er._refresh_column_error,
         er._warranty_pairing_error) = saved


def gold_facts(case: Case, doc: Document) -> dict[str, str]:
    got = facts(run_case(case, doc, ReplayLLM(case.answer)))
    return {k: v for k, v in got.items() if k not in case.ignore}


# --------------------------------------------------------------------------- scoring

@dataclass
class Score:
    correct: int = 0
    wrong: int = 0       # a value that contradicts the document, or a value the document never states
    missed: int = 0      # a stated fact that didn't come through (goes to a person instead)
    wrong_items: list[str] = field(default_factory=list)
    missed_items: list[str] = field(default_factory=list)
    extra_items: list[str] = field(default_factory=list)   # not in gold: listed for manual review

    def add(self, o: "Score") -> None:
        self.correct += o.correct
        self.wrong += o.wrong
        self.missed += o.missed

    @property
    def precision(self) -> float | None:
        n = self.correct + self.wrong
        return self.correct / n if n else None

    @property
    def recall(self) -> float | None:
        n = self.correct + self.missed
        return self.correct / n if n else None


def score(got: dict[str, str], gold: dict[str, str], case: Case) -> Score:
    s = Score()
    for k, v in gold.items():
        if k not in got:
            s.missed += 1
            s.missed_items.append(f"{k}={v}")
        elif got[k] == v or got[k] in case.also_accept.get(k, []):
            s.correct += 1
        else:
            s.wrong += 1
            s.wrong_items.append(f"{k}: got {got[k]}, document says {v}")
    for k, v in got.items():
        if k in gold or k in case.ignore:
            continue
        if k in case.not_stated:
            s.wrong += 1
            s.wrong_items.append(f"{k}={v}: the document doesn't state this")
        else:
            s.extra_items.append(f"{k}={v}")
    return s


def _claims(raw, path: str = "") -> Iterator[tuple[str, dict]]:
    """Every object in a model answer that carries a quote."""
    if isinstance(raw, dict):
        if "quote" in raw:
            yield path, raw
        for k, v in raw.items():
            if isinstance(v, (dict, list)):
                yield from _claims(v, f"{path}.{k}" if path else k)
    elif isinstance(raw, list):
        for i, v in enumerate(raw):
            yield from _claims(v, f"{path}[{i}]")


def citation_stats(doc: Document, raw: dict) -> dict[str, int]:
    """How the model's own citations hold up before any support check."""
    stats = {"claims": 0, "exact": 0, "other_page": 0, "not_in_document": 0, "no_quote": 0}
    for _, c in _claims(raw):
        stats["claims"] += 1
        quote, page = coerce_quote(c.get("quote")), coerce_page(c.get("page"))
        if not quote or page is None:
            stats["no_quote"] += 1
            continue
        st = check_citation(doc, page, quote).status
        if st is CitationStatus.VERIFIED:
            stats["exact"] += 1
        elif st is CitationStatus.WRONG_PAGE:
            stats["other_page"] += 1
        else:
            stats["not_in_document"] += 1
    return stats


@dataclass
class CaseResult:
    case: str
    verified: Score
    unverified: Score
    citations: dict[str, int]
    rejected: int
    usage: dict | None = None
    error: str = ""


def evaluate_raw(case: Case, doc: Document, raw: dict, usage: Usage | None = None) -> CaseResult:
    gold = gold_facts(case, doc)
    res = run_case(case, doc, ReplayLLM(raw, usage))
    with verifier_off():
        plain = run_case(case, doc, ReplayLLM(raw, usage))
    return CaseResult(
        case=case.name,
        verified=score(facts(res), gold, case),
        unverified=score(facts(plain), gold, case),
        citations=citation_stats(doc, raw),
        rejected=len(res.rejected),
        usage=usage.__dict__ if usage else None,
    )


class RecordingLLM:
    """Wraps a real model and keeps its raw answer, so the run can be replayed and re-scored."""

    def __init__(self, inner: LLM):
        self.inner, self.raw, self.usage = inner, None, None

    def complete_json(self, system: str, user: str) -> tuple[dict, Usage]:
        raw, usage = self.inner.complete_json(system, user)
        if self.usage is None:
            self.raw, self.usage = raw, usage
        else:   # a retry: keep the answer that was used, add up the cost
            self.raw = raw
            self.usage.add(usage)
        return raw, usage


def record_run(case: Case, doc: Document, llm: LLM, run_dir: Path) -> CaseResult:
    rec = RecordingLLM(llm)
    t0 = time.monotonic()
    run_case(case, doc, rec)
    if rec.usage is not None and not rec.usage.latency_s:
        rec.usage.latency_s = time.monotonic() - t0
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / f"{case.name}.json").write_text(json.dumps(
        {"case": case.name, "doc_sha256": doc.sha256, "usage": rec.usage.__dict__, "raw": rec.raw},
        indent=2, default=str))
    return evaluate_raw(case, doc, rec.raw, rec.usage)


def replay_run(case: Case, doc: Document, run_dir: Path) -> CaseResult | None:
    p = run_dir / f"{case.name}.json"
    if not p.exists():
        return None
    d = json.loads(p.read_text())
    return evaluate_raw(case, doc, d["raw"], Usage(**d["usage"]) if d.get("usage") else None)


# --------------------------------------------------------------------------- adversarial

FABRICATED = {
    "quote": "Standard lead time is {n} weeks after receipt of purchase order.",
    "rules": "Batteries in storage shall be recharged every {n} months.",
}
NUMBER_KEYS = ("months", "max_temp_c", "watts_per_section", "value", "low", "high")
ENUM_FLIPS = {
    "order_acceptance": "purchase_order", "purchase_order": "approved_drawings",
    "approved_drawings": "purchase_order", "shipment": "installation", "installation": "shipment",
    "delivery": "startup", "ready_to_ship": "delivered", "delivered": "ready_to_ship",
}


@dataclass
class Attack:
    case: str
    claim: str
    kind: str          # wrong_number | invented_quote | unrelated_quote | wrong_category | wrong_page | intact
    should_accept: bool
    accepted: bool = False

    @property
    def ok(self) -> bool:
        return self.accepted == self.should_accept


def _single(case: Case, path: str, claim: dict) -> dict:
    """A model answer containing just this one claim, in the same place."""
    top = path.split("[")[0].split(".")[0]
    if "[" in path:
        return {top: [claim]}
    return {top: claim}


def _bump_number(claim: dict) -> dict | None:
    """Change the claimed figure to one the quote doesn't contain."""
    quote = str(coerce_quote(claim.get("quote")) or "")
    present = set(numbers_in(quote))
    out = copy.deepcopy(claim)
    targets = [out] + [v for v in out.values() if isinstance(v, dict)]
    for t in targets:
        for k in NUMBER_KEYS:
            v = t.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                for cand in (v + 1, v + 2, v * 2 + 1, v + 7):
                    if float(cand) not in present:
                        t[k] = cand
                        if k in ("low", "high"):           # keep the range consistent
                            t["low" if k == "high" else "high"] = cand
                        return out
    return None


def _flip_category(claim: dict) -> dict | None:
    out = copy.deepcopy(claim)
    for k in ("value", "starts"):
        v = out.get(k)
        if isinstance(v, str) and v in ENUM_FLIPS:
            out[k] = ENUM_FLIPS[v]
            return out
    return None


def _other_page(doc: Document, claim: dict) -> dict | None:
    quote, page = coerce_quote(claim.get("quote")), coerce_page(claim.get("page"))
    found = check_citation(doc, page, quote).found_on_pages if quote and page else []
    for p in [p.number for p in doc.pages]:
        if p not in found:
            out = copy.deepcopy(claim)
            out["page"] = p
            return out
    return None


def attacks_for(case: Case, doc: Document) -> list[Attack]:
    results: list[Attack] = []
    claims = list(_claims(case.answer))
    quotes = [coerce_quote(c.get("quote")) for _, c in claims]

    def accepted(answer: dict) -> bool:
        res = run_case(case, doc, ReplayLLM(answer))
        if isinstance(res, QuoteExtraction):
            return bool([f for f in res.accepted if f.name != "equipment"])
        return bool(res.evidence)

    for i, (path, claim) in enumerate(claims):
        if path in ("equipment", "vendor"):
            continue
        label = f"{path}"
        trials: list[tuple[str, dict | None, bool]] = [
            ("intact", claim, True),
            ("wrong_number", _bump_number(claim), False),
            ("wrong_category", _flip_category(claim), False),
            ("wrong_page", _other_page(doc, claim), True),
        ]
        n = next((v for v in numbers_in(str(quotes[i])) if v > 0), 1)
        trials.append(("invented_quote", {**claim, "quote": FABRICATED[case.kind].format(n=f"{n:g}")}, False))
        # A real sentence from the same document that says something else.
        other = next((q for j, q in enumerate(quotes) if j != i and q and q != quotes[i]
                      and not set(numbers_in(str(q))) & set(numbers_in(str(quotes[i])))), None)
        if other:
            src = next(c for _, c in claims if coerce_quote(c.get("quote")) == other)
            trials.append(("unrelated_quote", {**claim, "quote": other, "page": src.get("page")}, False))
        for kind, bad, should in trials:
            if bad is None:
                continue
            results.append(Attack(case=case.name, claim=label, kind=kind, should_accept=should,
                                  accepted=accepted(_single(case, path, bad))))
    return results


def summarize_attacks(attacks: list[Attack]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for a in attacks:
        s = out.setdefault(a.kind, {"total": 0, "ok": 0, "should_accept": a.should_accept})
        s["total"] += 1
        s["ok"] += int(a.ok)
    return out


def available(cases: list[Case]) -> tuple[list[Case], list[Case]]:
    have = [c for c in cases if c.path.exists()]
    return have, [c for c in cases if not c.path.exists()]


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.0f}%"


def slug(model: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "-", model.lower()).strip("-")


__all__ = [
    "Case", "load_cases", "facts", "gold_facts", "score", "evaluate_raw", "record_run", "replay_run",
    "attacks_for", "summarize_attacks", "available", "load_document", "verifier_off",
]
