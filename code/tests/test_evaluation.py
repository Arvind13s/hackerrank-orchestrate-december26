"""Unit tests for code/evaluation/verifier.py, judge.py, and main.py."""
from __future__ import annotations

import csv
import json

from evaluation.main import compute_sample_benchmark, render_evaluation_markdown, run_self_tests
from evaluation.verifier import evaluate_case
from tools import EvidenceLedger, ToolContext


def test_evaluator_fixtures_self_test() -> None:
    st = run_self_tests()
    assert st["total"] == 6
    assert st["passed"] == 6, st
    assert st["all_passed"] is True


def test_sample_benchmark_and_judge_rationale_hook() -> None:
    with open("dataset/sample_output.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))[:3]
    bench = compute_sample_benchmark(
        rows,
        rows,
        judge_caller=lambda kind, payload: {"supported": True, "score": 5, "issue": ""},
    )
    assert bench["allocation_exact_matches"] == 3
    assert bench["mean_allocation_jaccard"] == 1.0
    assert bench["rationale_llm_judged"] == 3
    assert bench["rationale_llm_supported"] == 3


def test_render_evaluation_markdown_sections() -> None:
    ctx = ToolContext(ledger=EvidenceLedger())
    try:
        with open("dataset/sample_output.csv", encoding="utf-8") as f:
            row = next(csv.DictReader(f))
        ev = evaluate_case(row, ctx=ctx, trace_path=None, require_trace=False)
        md = render_evaluation_markdown([ev], title="Test Report")
        assert "## Summary" in md
        assert "## Failure Categories & Agent Improvements Driven" in md
        assert "## Per-Case Verdicts" in md
        assert "`case_01`" in md
    finally:
        ctx.close()
