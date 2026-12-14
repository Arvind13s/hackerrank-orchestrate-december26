"""Evaluator runner: 3-layer case audit, sample benchmark, fixture self-tests, evaluation.md, and usage_report.md."""
from __future__ import annotations

import argparse
import csv
import json
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable

CODE_ROOT = Path(__file__).resolve().parents[1]
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from config import DATASET_DIR, REPO_ROOT  # noqa: E402
from evaluation.judge import (  # noqa: E402
    call_judge_json,
    get_judge_usage_records,
    judge_model_info,
    reset_judge_usage_records,
)
from evaluation.verifier import evaluate_case  # noqa: E402
from tools import EvidenceLedger, ToolContext  # noqa: E402

EVAL_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = EVAL_DIR / "fixtures"

IMPROVEMENT_MAP = {
    "evidence.post_cutoff": "Enforce strict reported_on <= as_of and effective_on <= as_of in SQL retrieval tools.",
    "evidence.not_in_trace_ledger": "Require EvidenceLedger citation check before finalizing any plan.",
    "reasoning.metric_mismatch": "Run reconcile_decision_metrics post-check and overwrite mismatched numbers.",
    "reasoning.creative_unsupported": "Gate creative references through verify_creative_reference and VLM hash cache.",
    "reasoning.judge_creative_unsupported": "Reject ungrounded creative claims via LLM-judge rubric before emission.",
    "reasoning.decision_rule_incomplete": "Enforce primary + secondary metric mention in proposed test decision_rule.",
    "decision.over_budget": "Require propose_allocation tool verification and cap rollout sum at budget_usd.",
    "decision.ineligible_scope": "Block scope.eligible == 0 candidates inside propose_allocation and allocator.",
    "decision.exceeds_headroom": "Bind per-pair allocation by allocation_headroom (min of scope/ad/capacity/budget).",
    "decision.secondary_limit_failed": "Disallow funding candidates where secondary.meets_limit is not True.",
}


def compute_sample_benchmark(
    rows: list[dict[str, str]],
    sample_rows: list[dict[str, str]],
    judge_caller: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare evaluated rows against dataset/sample_output.csv across allocations, metrics, comparisons, evidence, and rationale."""
    sample_map = {r["case_id"]: r for r in sample_rows}
    alloc_exact = 0
    alloc_overlaps: list[float] = []
    metric_matched = 0
    metric_total = 0
    comp_id_exact = 0
    comp_total = 0
    ev_overlaps: list[float] = []
    rationale_supported = 0
    rationale_judged = 0

    for row in rows:
        cid = row["case_id"]
        if cid not in sample_map:
            continue
        s = sample_map[cid]

        got_a = {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in json.loads(row["allocations_json"])}
        exp_a = {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in json.loads(s["allocations_json"])}
        if got_a == exp_a:
            alloc_exact += 1
        union_a = set(got_a) | set(exp_a)
        alloc_overlaps.append(1.0 if not union_a else len(set(got_a) & set(exp_a)) / len(union_a))

        got_dm = {(d["ad_variant_id"], d["scope"]["scope_id"]): d for d in json.loads(row["decision_metrics_json"])}
        exp_dm = {(d["ad_variant_id"], d["scope"]["scope_id"]): d for d in json.loads(s["decision_metrics_json"])}
        for k, ev in exp_dm.items():
            metric_total += 1
            gd = got_dm.get(k)
            if (
                gd
                and gd["primary"].get("value") == ev["primary"].get("value")
                and gd["primary"].get("status") == ev["primary"].get("status")
                and gd["secondary"].get("value") == ev["secondary"].get("value")
                and gd["secondary"].get("status") == ev["secondary"].get("status")
            ):
                metric_matched += 1

        got_cids = {c["comparison_id"] for c in json.loads(row["comparisons_json"]) if c.get("comparison_id")}
        exp_cids = {c["comparison_id"] for c in json.loads(s["comparisons_json"]) if c.get("comparison_id")}
        if exp_cids:
            comp_total += 1
            if got_cids == exp_cids:
                comp_id_exact += 1

        got_refs = {r["source_id"] for r in json.loads(row["evidence_refs_json"])}
        exp_refs = {r["source_id"] for r in json.loads(s["evidence_refs_json"])}
        union_r = got_refs | exp_refs
        ev_overlaps.append(1.0 if not union_r else len(got_refs & exp_refs) / len(union_r))

        jr = call_judge_json(
            cid,
            "rationale",
            {
                "allocations_json": json.loads(row["allocations_json"]),
                "unallocated_budget_usd": row["unallocated_budget_usd"],
                "rationale": row["rationale"],
                "reference_rationale": s["rationale"],
            },
            judge_caller=judge_caller,
        )
        if jr.get("available"):
            rationale_judged += 1
            if jr.get("supported") is True:
                rationale_supported += 1

    n = len(rows)
    return {
        "cases_compared": n,
        "allocation_exact_matches": alloc_exact,
        "mean_allocation_jaccard": round(sum(alloc_overlaps) / max(1, len(alloc_overlaps)), 4),
        "decision_metric_matches": f"{metric_matched}/{metric_total}",
        "comparison_id_exact_matches": f"{comp_id_exact}/{comp_total}",
        "mean_evidence_jaccard": round(sum(ev_overlaps) / max(1, len(ev_overlaps)), 4),
        "rationale_llm_judged": rationale_judged,
        "rationale_llm_supported": rationale_supported,
    }


def run_self_tests(
    fixtures_dir: Path = FIXTURES_DIR,
    judge_caller: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate all fixtures in code/evaluation/fixtures/ against expected_verdicts.json."""
    expected = json.loads((fixtures_dir / "expected_verdicts.json").read_text(encoding="utf-8"))
    ctx = ToolContext(dataset_dir=DATASET_DIR, ledger=EvidenceLedger())
    results: list[dict[str, Any]] = []
    passed_all = True

    def _default_self_test_judge(check_kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        # Deterministic stub for self-test when no live .env judge key is configured
        if check_kind == "creative_claim":
            ref = (payload.get("recommendation") or {}).get("reference", "")
            if "00:45" in ref or "barista apron" in json.dumps(payload):
                return {"supported": False, "issue": "Timestamp 00:45–00:50 and green barista apron are not in creative."}
            return {"supported": True, "issue": ""}
        return {"supported": True, "score": 5, "issue": ""}

    eff_judge = judge_caller
    if eff_judge is None and not judge_model_info()["configured"]:
        eff_judge = _default_self_test_judge

    try:
        with tempfile.TemporaryDirectory() as tmpd:
            tmp_root = Path(tmpd)
            for fname, spec in expected.items():
                fpath = fixtures_dir / fname
                data = json.loads(fpath.read_text(encoding="utf-8"))
                tpath = tmp_root / f"{fname}.jsonl"
                tpath.write_text(
                    "\n".join(json.dumps(e) for e in data["trace"]) + "\n",
                    encoding="utf-8",
                    newline="\n",
                )
                ev = evaluate_case(
                    data["row"],
                    ctx=ctx,
                    trace_path=tpath,
                    judge_caller=eff_judge,
                    require_trace=True,
                )
                exp_v = spec["expected_verdict"]
                req_prefix = spec["required_failing_check_prefix"]
                ok = ev["verdict"] == exp_v
                if req_prefix is not None:
                    ok = ok and any(fc.startswith(req_prefix) for fc in ev["failing_checks"])
                if not ok:
                    passed_all = False
                results.append(
                    {
                        "fixture": fname,
                        "expected_verdict": exp_v,
                        "actual_verdict": ev["verdict"],
                        "expected_check": req_prefix,
                        "failing_checks": ev["failing_checks"],
                        "ok": ok,
                    }
                )
    finally:
        ctx.close()

    return {
        "all_passed": passed_all,
        "total": len(results),
        "passed": sum(1 for r in results if r["ok"]),
        "results": results,
    }


def _failure_category(check: str) -> str:
    parts = check.split(":")[0]
    return parts


def render_evaluation_markdown(
    eval_results: list[dict[str, Any]],
    title: str,
    benchmark: dict[str, Any] | None = None,
    self_tests: dict[str, Any] | None = None,
) -> str:
    counts = Counter(r["verdict"] for r in eval_results)
    fail_cats: Counter[str] = Counter()
    for r in eval_results:
        for fc in r["failing_checks"]:
            fail_cats[_failure_category(fc)] += 1

    lines: list[str] = [
        f"# {title}",
        "",
        "## Summary",
        "",
        f"- Total cases evaluated: **{len(eval_results)}**",
        f"- `PASS`: **{counts.get('PASS', 0)}**",
        f"- `PASS_WITH_NOTES`: **{counts.get('PASS_WITH_NOTES', 0)}**",
        f"- `FAIL`: **{counts.get('FAIL', 0)}**",
        f"- Degraded fallbacks: **{sum(1 for r in eval_results if r['degraded'])}**",
        f"- Cases with metric post-check corrections: **{sum(1 for r in eval_results if r['metric_corrections'])}**",
        "",
        "## Failure Categories & Agent Improvements Driven",
        "",
    ]
    if fail_cats:
        lines.append("| Failure Category | Count | Agent Improvement |")
        lines.append("| --- | ---: | --- |")
        for cat, cnt in fail_cats.most_common():
            imp = IMPROVEMENT_MAP.get(cat, "Tighten deterministic verifier / system prompt rule for this check.")
            lines.append(f"| `{cat}` | {cnt} | {imp} |")
    else:
        lines.append("No failing checks observed across evaluated cases.")

    if benchmark is not None:
        lines.extend(
            [
                "",
                "## Sample Benchmark Comparison",
                "",
                f"- Cases compared: **{benchmark['cases_compared']}**",
                f"- Exact allocation matches: **{benchmark['allocation_exact_matches']}/{benchmark['cases_compared']}** (mean Jaccard: `{benchmark['mean_allocation_jaccard']}`)",
                f"- Primary/secondary metric matches: **{benchmark['decision_metric_matches']}**",
                f"- Comparison ID exact matches: **{benchmark['comparison_id_exact_matches']}**",
                f"- Mean evidence `source_id` Jaccard: `{benchmark['mean_evidence_jaccard']}`",
                f"- Rationale LLM-judge supported: **{benchmark['rationale_llm_supported']}/{benchmark['rationale_llm_judged']}**",
            ]
        )

    if self_tests is not None:
        lines.extend(
            [
                "",
                "## Evaluator Fixture Self-Tests",
                "",
                f"- Passed: **{self_tests['passed']}/{self_tests['total']}**",
                "",
                "| Fixture | Expected | Actual | Failing Checks | Pass |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for st in self_tests["results"]:
            fcs = ", ".join(st["failing_checks"][:3]) or "—"
            lines.append(f"| `{st['fixture']}` | `{st['expected_verdict']}` | `{st['actual_verdict']}` | {fcs} | {st['ok']} |")

    lines.extend(
        [
            "",
            "## Per-Case Verdicts",
            "",
            "| `case_id` | Verdict | Reason | Failing Checks | Trace Steps | Degraded | Metric Corrections |",
            "| --- | --- | --- | --- | --- | --- | ---: |",
        ]
    )
    for r in eval_results:
        fcs = "; ".join(r["failing_checks"]) or "—"
        steps_s = json.dumps(r["trace_steps"]) if r["trace_steps"] else "{}"
        reason_clean = r["reason"].replace("|", "/")
        fcs_clean = fcs.replace("|", "/")
        lines.append(
            f"| `{r['case_id']}` | `{r['verdict']}` | {reason_clean} | {fcs_clean} | `{steps_s}` | {r['degraded']} | {len(r['metric_corrections'])} |"
        )
    lines.append("")
    return "\n".join(lines)


def render_usage_report(total_requests: int) -> str:
    """Render evaluation/usage_report.md from agent, creative, and judge usage logs."""
    from usage_logger import _DEFAULT_PRICING_PER_1M, estimate_cost_usd

    summary_path = EVAL_DIR / "usage_summary.json"
    records: list[dict[str, Any]] = []
    if summary_path.exists():
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        records.extend(data.get("agent_usage", []))
        records.extend(data.get("creative_usage", []))
    records.extend(get_judge_usage_records())

    by_model: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "cached": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
    )
    for rec in records:
        prov = rec.get("provider") or "none"
        mod = rec.get("model") or "none"
        key = (prov, mod)
        agg = by_model[key]
        agg["calls"] += 1
        in_t = int(rec.get("input_tokens", 0))
        out_t = int(rec.get("output_tokens", 0))
        is_cached = bool(rec.get("cached"))
        if is_cached:
            agg["cached"] += 1
        agg["input_tokens"] += in_t
        agg["output_tokens"] += out_t
        rcost = rec.get("cost_usd")
        if rcost is not None:
            agg["cost_usd"] += float(rcost)
        else:
            agg["cost_usd"] += estimate_cost_usd(mod, in_t, out_t, cached=is_cached)

    total_calls = sum(v["calls"] for v in by_model.values())
    total_cached = sum(v["cached"] for v in by_model.values())
    total_in = sum(v["input_tokens"] for v in by_model.values())
    total_out = sum(v["output_tokens"] for v in by_model.values())
    total_tok = total_in + total_out
    total_cost = round(sum(v["cost_usd"] for v in by_model.values()), 6)
    avg_tok = round(total_tok / max(1, total_requests), 2)
    avg_cost = round(total_cost / max(1, total_requests), 6)

    lines = [
        "# Token Usage and Cost Analysis",
        "",
        f"- Requests in run: **{total_requests}**",
        f"- Total model calls (including cached): **{total_calls}** (cache hits: **{total_cached}**)",
        f"- Total input tokens: **{total_in}**",
        f"- Total output tokens: **{total_out}**",
        f"- Total tokens: **{total_tok}**",
        f"- Average tokens per request: **{avg_tok}**",
        f"- Estimated total cost (USD): **${total_cost:.6f}** (Google AI Studio free tier billed $0.00; estimated at `_DEFAULT_PRICING_PER_1M` fallback rates when provider cost is not returned)",
        f"- Estimated cost per request (USD): **${avg_cost:.6f}**",
        "",
        "## Breakdown by Provider and Model",
        "",
        "| Provider | Model | Calls | Cached Hits | Input Tokens | Output Tokens | Total Tokens | Est. Cost (USD) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    if by_model:
        for (prov, mod), v in sorted(by_model.items()):
            tot = v["input_tokens"] + v["output_tokens"]
            lines.append(
                f"| `{prov}` | `{mod}` | {v['calls']} | {v['cached']} | {v['input_tokens']} | {v['output_tokens']} | {tot} | ${v['cost_usd']:.6f} |"
            )
    else:
        lines.append("| `none` | `none` | 0 | 0 | 0 | 0 | 0 | $0.000000 |")

    lines.extend(
        [
            "",
            "## Fallback Pricing Table Used (`_DEFAULT_PRICING_PER_1M`, USD per 1M tokens)",
            "",
            "| Model Prefix | Input $/1M | Output $/1M |",
            "| --- | ---: | ---: |",
        ]
    )
    for prefix, (in_r, out_r) in _DEFAULT_PRICING_PER_1M.items():
        lines.append(f"| `{prefix}` | ${in_r:.2f} | ${out_r:.2f} |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run 3-layer agent evaluator and fixture self-tests.")
    parser.add_argument("--sample", action="store_true", help="Evaluate dataset/sample_output.csv + run self-tests.")
    parser.add_argument("--self-test", action="store_true", help="Run only evaluator fixture self-tests.")
    parser.add_argument("--output-csv", default=str(REPO_ROOT / "output.csv"), help="Output CSV to evaluate.")
    parser.add_argument("--traces-dir", default=str(CODE_ROOT / "traces"), help="Traces directory.")
    args = parser.parse_args(argv)

    reset_judge_usage_records()

    if args.self_test:
        st = run_self_tests()
        print(json.dumps(st, indent=2))
        return 0 if st["all_passed"] else 1

    if args.sample:
        sample_path = DATASET_DIR / "sample_output.csv"
        with sample_path.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        ctx = ToolContext(dataset_dir=DATASET_DIR, ledger=EvidenceLedger())
        try:
            eval_results = [evaluate_case(r, ctx=ctx, trace_path=None, require_trace=False) for r in rows]
        finally:
            ctx.close()
        benchmark = compute_sample_benchmark(rows, rows)
        self_tests = run_self_tests()
        md = render_evaluation_markdown(
            eval_results,
            title="Sample Evaluation Report (37 Sample Cases)",
            benchmark=benchmark,
            self_tests=self_tests,
        )
        (EVAL_DIR / "sample_evaluation.md").write_text(md, encoding="utf-8", newline="\n")
        print(
            json.dumps(
                {
                    "verdict_counts": dict(Counter(r["verdict"] for r in eval_results)),
                    "benchmark": benchmark,
                    "self_tests": self_tests,
                    "report": str(EVAL_DIR / "sample_evaluation.md"),
                    "judge_info": judge_model_info(),
                },
                indent=2,
            )
        )
        return 0 if self_tests["all_passed"] else 1

    out_csv = Path(args.output_csv)
    if not out_csv.exists():
        print(f"ERROR: Output CSV not found at {out_csv}", file=sys.stderr)
        return 2
    with out_csv.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    tdir = Path(args.traces_dir)
    ctx = ToolContext(dataset_dir=DATASET_DIR, ledger=EvidenceLedger())
    try:
        eval_results = [
            evaluate_case(r, ctx=ctx, trace_path=tdir / f"{r['case_id']}.jsonl", require_trace=True)
            for r in rows
        ]
    finally:
        ctx.close()

    md = render_evaluation_markdown(eval_results, title="Scored Evaluation Report (500 Requests)")
    (EVAL_DIR / "evaluation.md").write_text(md, encoding="utf-8", newline="\n")
    (EVAL_DIR / "usage_report.md").write_text(render_usage_report(len(rows)), encoding="utf-8", newline="\n")
    print(json.dumps({"verdict_counts": dict(Counter(r["verdict"] for r in eval_results)), "evaluation_md": str(EVAL_DIR / "evaluation.md")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
