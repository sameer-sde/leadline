"""Score Leadline on real documents.

    python scripts/eval.py adversarial      # no model or key needed
    python scripts/eval.py live             # runs the model set by LEADLINE_PROVIDER / LEADLINE_MODEL
    python scripts/eval.py replay           # re-scores every recorded run in eval/runs/ (no key needed)

`live` saves each raw model answer to eval/runs/<model>/ so the run can be replayed and checked by
anyone. Every mode writes eval/RESULTS.md.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from leadline.evaluate import (  # noqa: E402
    ROOT,
    RUNS_DIR,
    CaseResult,
    Score,
    attacks_for,
    available,
    load_cases,
    pct,
    record_run,
    replay_run,
    slug,
    summarize_attacks,
)
from leadline.llm import MODEL_PRICES  # noqa: E402
from leadline.pdf_reader import load_document  # noqa: E402

RESULTS = ROOT / "eval" / "RESULTS.md"

ATTACK_LABELS = {
    "wrong_number": "Wrong number, real quote",
    "invented_quote": "Invented quote",
    "unrelated_quote": "Real quote that says something else",
    "wrong_category": "Wrong category (e.g. PO vs contract start)",
    "intact": "Correct claim (must be kept)",
    "wrong_page": "Correct quote, wrong page (must be kept)",
}


def adversarial_section(cases) -> list[str]:
    attacks = []
    for c in cases:
        attacks += attacks_for(c, load_document(c.path))
    summary = summarize_attacks(attacks)
    lines = ["## Corrupted claims (no model needed)", "",
             "Each correct claim in the gold set was corrupted the way models actually fail, "
             "then sent through the verifier.", "",
             "| Corruption | Cases | Handled correctly |", "|---|---:|---:|"]
    order = ["wrong_number", "invented_quote", "unrelated_quote", "wrong_category", "intact", "wrong_page"]
    for k in order:
        if k in summary:
            s = summary[k]
            lines.append(f"| {ATTACK_LABELS[k]} | {s['total']} | {s['ok']}/{s['total']} |")
    bad = [s for k, s in summary.items() if not s["should_accept"]]
    good = [s for k, s in summary.items() if s["should_accept"]]
    caught, total_bad = sum(s["ok"] for s in bad), sum(s["total"] for s in bad)
    kept, total_good = sum(s["ok"] for s in good), sum(s["total"] for s in good)
    lines += ["", f"**{caught}/{total_bad} corrupted claims stopped; {kept}/{total_good} correct claims kept.**"]
    failures = [a for a in attacks if not a.ok]
    if failures:
        lines += ["", "Not handled:"] + [f"- {a.case} {a.claim}: {a.kind}" for a in failures]
    print("\n".join(lines))
    return lines


def model_section(model: str, results: list[CaseResult]) -> list[str]:
    v, u = Score(), Score()
    cites = {"claims": 0, "exact": 0, "other_page": 0, "not_in_document": 0, "no_quote": 0}
    tokens_in = tokens_out = 0
    latency = 0.0
    cost: float | None = 0.0
    for r in results:
        v.add(r.verified)
        u.add(r.unverified)
        for k in cites:
            cites[k] += r.citations.get(k, 0)
        if r.usage:
            tokens_in += r.usage.get("input_tokens", 0)
            tokens_out += r.usage.get("output_tokens", 0)
            latency += r.usage.get("latency_s", 0.0)
            c = r.usage.get("cost_usd")
            if c is None and r.usage.get("model") in MODEL_PRICES:   # recorded before prices were known
                p_in, p_out = MODEL_PRICES[r.usage["model"]]
                c = (r.usage.get("input_tokens", 0) * p_in + r.usage.get("output_tokens", 0) * p_out) / 1_000_000
            cost = None if cost is None or c is None else cost + c
    n = len(results)
    lines = [f"## {model}", "",
             f"{n} documents. Facts compared with the hand-checked gold set.", "",
             "| | Without verifier | Leadline (verified) |", "|---|---:|---:|",
             f"| Correct facts | {u.correct} | {v.correct} |",
             f"| Wrong or unstated values in output | {u.wrong} | {v.wrong} |",
             f"| Precision (correct / output) | {pct(u.precision)} | {pct(v.precision)} |",
             f"| Recall (correct / gold) | {pct(u.recall)} | {pct(v.recall)} |",
             f"| Facts sent to a person instead | {u.missed} | {v.missed} |", "",
             f"Model citations: {cites['exact']}/{cites['claims']} exact, {cites['other_page']} on another page, "
             f"{cites['not_in_document']} not in the document, {cites['no_quote']} without a quote.", "",
             f"Cost: {tokens_in:,} input + {tokens_out:,} output tokens, {latency:.1f}s total "
             f"({latency / max(n, 1):.1f}s per document), "
             + ("price not set" if cost is None else f"${cost:.4f} (${cost / max(n, 1):.4f} per document)") + ".", ""]
    for r in results:
        for w in r.unverified.wrong_items:
            stopped = w not in r.verified.wrong_items
            lines.append(f"- {r.case}: {w} ({'stopped by verifier' if stopped else 'NOT stopped'})")
        for m in r.verified.missed_items:
            lines.append(f"- {r.case}: missed {m} (handed to a person)")
        for e in r.verified.extra_items:
            lines.append(f"- {r.case}: extra {e} (not in gold, review)")
    print("\n".join(lines))
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["adversarial", "live", "replay"])
    ap.add_argument("--only", help="only cases whose name contains this text")
    a = ap.parse_args()

    cases = [c for c in load_cases() if not a.only or a.only in c.name]
    cases, missing = available(cases)
    for c in missing:
        print(f"skip {c.name}: {c.doc} not downloaded (python scripts/fetch_docs.py)")
    if not cases:
        return 1

    report = ["# Leadline evaluation", "",
              f"Gold set: {len(cases)} cases from real vendor quotes and manufacturer manuals "
              "(eval/gold/). Every gold quote is checked against the PDF text.", ""]
    report += adversarial_section(cases) + [""]

    if a.mode == "live":
        from leadline.llm import from_env
        llm = from_env()
        model = slug(getattr(llm, "model", "model"))
        run_dir = RUNS_DIR / model
        results = []
        for c in cases:
            print(f"running {c.name} ...", flush=True)
            try:
                results.append(record_run(c, load_document(c.path), llm, run_dir))
            except Exception as err:  # keep going: one bad document shouldn't lose the run
                print(f"  failed: {err}")
        report += model_section(model, results)

    if a.mode in ("replay", "live"):
        for run_dir in sorted(p for p in RUNS_DIR.glob("*") if p.is_dir()):
            if a.mode == "live" and run_dir.name == model:
                continue
            results = [r for c in cases if (r := replay_run(c, load_document(c.path), run_dir))]
            if results:
                report += model_section(run_dir.name + " (recorded)", results)

    RESULTS.write_text("\n".join(report) + "\n")
    print(f"\nwrote {RESULTS.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
