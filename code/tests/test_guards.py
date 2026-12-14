"""Guard tests and 500-case batch resilience tests (circuit breaker, resume, usage log, cost projection)."""
from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from agent import CircuitBreaker, CircuitBreakerOpen, _cap_tool_json, run_case
from guards import check_output_guards
from main import run_batch
from schemas import OUTPUT_CSV_COLUMNS
from usage_logger import log_usage, summarize_usage_records


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=OUTPUT_CSV_COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def test_sample_output_passes_all_guards() -> None:
    res = check_output_guards(
        Path("dataset/sample_output.csv"),
        Path("dataset/sample_marketing_requests.csv"),
    )
    assert res["passed"] is True, res
    assert res["stats"]["top_pattern_pct"] < 30.0
    assert res["stats"]["unallocated_eq_budget_pct"] < 25.0


def test_guard_fails_on_repeated_allocation_pattern(tmp_path: Path) -> None:
    with open("dataset/sample_output.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))[:10]
    for r in rows[:4]:  # 40% share exact same allocation
        r["allocations_json"] = '[{"ad_variant_id":"ad_12","scope":{"scope_id":"scope_110"},"allocation_usd":55}]'
    out_csv = tmp_path / "rep.csv"
    _write_csv(out_csv, rows)
    res = check_output_guards(out_csv, Path("dataset/sample_marketing_requests.csv"), max_same_pattern_pct=30.0)
    assert res["passed"] is False
    assert any("Same allocation pattern repeated" in v for v in res["violations"])


def test_guard_fails_on_degraded_without_trace_reason(tmp_path: Path) -> None:
    with open("dataset/sample_output.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))[:5]
    out_csv = tmp_path / "deg.csv"
    _write_csv(out_csv, rows)
    tdir = tmp_path / "traces"
    tdir.mkdir()
    cid = rows[0]["case_id"]
    (tdir / f"{cid}.jsonl").write_text(
        json.dumps({"case_id": cid, "event": "complete", "degraded": True}) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    res = check_output_guards(out_csv, Path("dataset/sample_marketing_requests.csv"), traces_dir=tdir)
    assert res["passed"] is False
    assert any("Degraded rows missing trace reason" in v for v in res["violations"])

    # Adding degraded_fallback reason clears the guard violation
    (tdir / f"{cid}.jsonl").write_text(
        json.dumps({"case_id": cid, "event": "degraded_fallback", "reason": "Circuit breaker open"})
        + "\n"
        + json.dumps({"case_id": cid, "event": "complete", "degraded": True})
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    res_ok = check_output_guards(out_csv, Path("dataset/sample_marketing_requests.csv"), traces_dir=tdir)
    assert res_ok["passed"] is True


def test_guard_fails_on_all_empty_json_row_and_placeholder_unallocated(tmp_path: Path) -> None:
    with open("dataset/sample_output.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))[:6]
    with open("dataset/sample_marketing_requests.csv", encoding="utf-8") as f:
        reqs = {r["case_id"]: r["budget_usd"] for r in csv.DictReader(f)}

    # Make 1 row all-empty JSON columns and 3/6 (50%) placeholder unallocated == budget
    for r in rows[:3]:
        r["allocations_json"] = "[]"
        r["unallocated_budget_usd"] = reqs[r["case_id"]]
    rows[0]["decision_metrics_json"] = "[]"
    rows[0]["creative_recommendations_json"] = "[]"
    rows[0]["comparisons_json"] = "[]"
    rows[0]["evidence_refs_json"] = "[]"

    out_csv = tmp_path / "empty_placeholder.csv"
    _write_csv(out_csv, rows)
    res = check_output_guards(out_csv, Path("dataset/sample_marketing_requests.csv"), max_unallocated_full_pct=25.0)
    assert res["passed"] is False
    assert any("all-empty JSON columns" in v for v in res["violations"])
    assert any("unallocated == budget" in v for v in res["violations"])


def test_circuit_breaker_downgrade_and_open() -> None:
    cb = CircuitBreaker(threshold=2, fallback_model="cheap-mini")
    assert cb.current_model("big-pro") == "big-pro"
    assert cb.record_failure() == "ok"
    assert cb.record_failure() == "switched_to_fallback"
    assert cb.current_model("big-pro") == "cheap-mini"
    cb.record_success()
    assert cb.current_model("big-pro") == "cheap-mini"
    assert cb.record_failure() == "ok"
    assert cb.record_failure() == "opened_degraded"
    with pytest.raises(CircuitBreakerOpen):
        cb.current_model("big-pro")


def test_batch_resume_retry_never_fatal_and_usage_projection(tmp_path: Path) -> None:
    # Build tiny 4-case input CSV
    with open("dataset/sample_marketing_requests.csv", encoding="utf-8") as f:
        in_rows = list(csv.DictReader(f))[:4]
    in_csv = tmp_path / "in.csv"
    with in_csv.open("w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=list(in_rows[0].keys()), lineterminator="\n")
        w.writeheader()
        w.writerows(in_rows)

    calls = 0

    def flaky_llm(messages, tools, turn_idx):
        nonlocal calls
        calls += 1
        user_msg = messages[1]["content"]
        # Force case_02 to throw an exception so retry + degraded fallback is exercised without aborting batch
        if "case_02" in user_msg:
            raise RuntimeError("Simulated 429/transient failure")
        if turn_idx == 0:
            cid = user_msg.split("`")[1]
            return {
                "content": "",
                "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "get_case_bundle", "arguments": json.dumps({"case_id": cid})}}],
                "input_tokens": 100,
                "output_tokens": 25,
            }
        # Find case_id from message
        cid = user_msg.split("`")[1]
        bundle = json.loads(messages[-1]["content"])
        bookable = [c for c in bundle["candidates"] if c["bookable"]]
        allocs = []
        if bookable:
            top = bookable[0]
            allocs.append({"ad_variant_id": top["ad"], "scope": {"scope_id": top["scope"]}, "allocation_usd": top["max_spend"]})
        plan = {
            "case_id": cid,
            "allocations_json": allocs,
            "unallocated_budget_usd": 0,
            "decision_metrics_json": [],
            "creative_recommendations_json": [],
            "comparisons_json": [],
            "evidence_refs_json": [{"source_id": cid, "detail": "Request evidence"}],
            "rationale": "Allocated top bookable placement.",
        }
        return {"content": json.dumps(plan), "tool_calls": [], "input_tokens": 80, "output_tokens": 60}

    out_csv = tmp_path / "out.csv"
    cdir = tmp_path / "cache"
    tdir = tmp_path / "traces"
    ulog = tmp_path / "eval" / ".usage_log.jsonl"

    s1 = run_batch(
        input_csv=in_csv,
        output_csv=out_csv,
        workers=2,
        resume=True,
        cache_dir=cdir,
        trace_dir=tdir,
        usage_log_path=ulog,
        llm_turn_caller=flaky_llm,
    )
    assert s1["total_cases"] == 4
    assert s1["newly_executed"] == 4
    assert s1["failed_after_retry_degraded"] == 1
    assert (cdir / "results" / "case_01.json").exists()
    assert (cdir / "results" / "case_02.json").exists()

    # Resume must skip all 4 checkpointed cases with 0 new LLM calls
    calls_before_resume = calls
    s2 = run_batch(
        input_csv=in_csv,
        output_csv=out_csv,
        workers=2,
        resume=True,
        cache_dir=cdir,
        trace_dir=tdir,
        usage_log_path=ulog,
        llm_turn_caller=flaky_llm,
    )
    assert s2["resumed_from_checkpoint"] == 4
    assert s2["newly_executed"] == 0
    assert calls == calls_before_resume

    # Verify usage logger & 500-case projection
    r1 = log_usage("case_01", "openai", "gpt-4o-mini", "agent", 1000, 250, False, log_path=ulog)
    proj = summarize_usage_records([r1], total_cases=1)
    assert proj["projected_500_cases"]["estimated_total_tokens"] == 625000
    assert proj["projected_500_cases"]["estimated_cost_usd"] > 0

    # Verify tool result size cap
    capped = json.loads(_cap_tool_json({"big": "x" * 5000}, max_chars=500))
    assert capped["truncated"] is True
    assert len(capped["preview"]) <= 500
