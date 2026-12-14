"""Unit tests for code/agent.py, code/allocator.py, code/schemas.py, and code/main.py."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent import run_case
from allocator import propose_allocation
from metrics import compute_case_metrics
from schemas import plan_to_csv_row
from tools import EvidenceLedger, ToolContext, get_brief, list_scopes


def test_propose_allocation_catches_all_violations() -> None:
    ctx = ToolContext(ledger=EvidenceLedger(case_id="case_01"))
    try:
        cm = compute_case_metrics("case_01", ctx=ctx)
        scopes = list_scopes("case_01", ctx=ctx)["scopes"]
        brief = get_brief("campaign_03", ctx=ctx)

        # Violate ad_cap ($55 for ad_12 in scope_110), failing secondary (ad_13 in scope_110), pending (ad_12 in scope_29)
        bad = propose_allocation(
            [
                {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_110"}, "allocation_usd": 65},
                {"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_110"}, "allocation_usd": 20},
                {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_29"}, "allocation_usd": 30},
            ],
            cm,
            scopes,
            brief=brief,
        )
        assert bad["valid"] is False
        joined = " | ".join(bad["violations"])
        assert "exceeds headroom" in joined
        assert "fails" in joined
        assert "pending" in joined

        # Valid allocation
        ok = propose_allocation(
            [
                {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_110"}, "allocation_usd": 55},
                {"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_29"}, "allocation_usd": 110},
            ],
            cm,
            scopes,
            brief=brief,
            proposed_test_cost_usd=15,
        )
        assert ok["valid"] is True
        assert ok["unallocated_budget_usd"] == 15.0
    finally:
        ctx.close()


def test_agent_tool_loop_repair_and_postcheck_corrections(tmp_path: Path) -> None:
    turn_log = []

    def scripted_llm(messages, tools, turn_idx):
        turn_log.append(turn_idx)
        if turn_idx == 0:
            return {
                "content": "",
                "tool_calls": [
                    {"id": "tc1", "type": "function", "function": {"name": "get_brief", "arguments": '{"campaign_id":"campaign_03"}'}},
                    {"id": "tc2", "type": "function", "function": {"name": "compute_metrics", "arguments": '{"case_id":"case_01"}'}},
                    {"id": "tc3", "type": "function", "function": {"name": "get_ab_tests", "arguments": '{"case_id":"case_01","as_of":"2026-06-05"}'}},
                    {"id": "tc4", "type": "function", "function": {"name": "get_video_segments", "arguments": '{"delivery_id":"delivery_03","as_of":"2026-06-05"}'}},
                ],
                "input_tokens": 100,
                "output_tokens": 40,
            }
        if turn_idx == 1:
            # Draft an invalid allocation ($70 > $55 cap) to test propose_allocation repair
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc5",
                        "type": "function",
                        "function": {
                            "name": "propose_allocation",
                            "arguments": json.dumps(
                                {
                                    "allocations": [
                                        {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_110"}, "allocation_usd": 70},
                                        {"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_29"}, "allocation_usd": 110},
                                    ]
                                }
                            ),
                        },
                    }
                ],
                "input_tokens": 120,
                "output_tokens": 30,
            }
        if turn_idx == 2:
            # Repair to $55 + $110
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc6",
                        "type": "function",
                        "function": {
                            "name": "propose_allocation",
                            "arguments": json.dumps(
                                {
                                    "allocations": [
                                        {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_110"}, "allocation_usd": 55},
                                        {"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_29"}, "allocation_usd": 110},
                                    ]
                                }
                            ),
                        },
                    }
                ],
                "input_tokens": 130,
                "output_tokens": 30,
            }
        # Final JSON with intentional wrong metric value (99.0 instead of 9.0) so post-check catches and fixes it
        final_plan = {
            "case_id": "case_01",
            "allocations_json": [
                {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_110"}, "allocation_usd": 55},
                {"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_29"}, "allocation_usd": 110},
            ],
            "unallocated_budget_usd": 15,
            "decision_metrics_json": [
                {
                    "ad_variant_id": "ad_12",
                    "scope": {"scope_id": "scope_110"},
                    "spend_usd": 72.0,
                    "qualifying_outcomes": 8,
                    "primary": {"name": "cost_per_outcome", "value": 99.0, "unit": "USD", "status": "confirmed"},
                    "secondary": {"name": "seven_day_uninstall_rate", "value": 4.0, "unit": "percent", "numerator": 1, "denominator": 25, "status": "confirmed", "operator": "<=", "limit": 10.0, "meets_limit": True},
                },
                {
                    "ad_variant_id": "ad_13",
                    "scope": {"scope_id": "scope_29"},
                    "spend_usd": 90.0,
                    "qualifying_outcomes": 15,
                    "primary": {"name": "cost_per_outcome", "value": 6.0, "unit": "USD", "status": "confirmed"},
                    "secondary": {"name": "seven_day_uninstall_rate", "value": 3.33, "unit": "percent", "numerator": 1, "denominator": 30, "status": "confirmed", "operator": "<=", "limit": 10.0, "meets_limit": True},
                },
            ],
            "creative_recommendations_json": [
                {"ad_variant_id": "ad_13", "element": "video opening", "reference": "00:03–00:04", "proposed_change": "Lead with the order-ahead phone shot.", "source_id": "video-segment_02"}
            ],
            "comparisons_json": [
                {"status": "analyzed", "comparison_id": "ab-test_01", "arms": ["arm_01", "arm_02"], "varied": ["video vs text"], "held_fixed": ["copy", "CTA", "audience"], "finding": "Text passed at 4% uninstalls ($9/order); video failed at 12% ($6/order)."}
            ],
            "evidence_refs_json": [
                {"source_id": "case_01", "detail": "$180 budget and 10% uninstall ceiling."},
                {"source_id": "ab-test_01", "detail": "Boston video vs text test."},
            ],
            "rationale": "Fund Boston text up to its $55 limit and Seattle video up to its $110 scope cap.",
        }
        return {"content": json.dumps(final_plan), "tool_calls": [], "input_tokens": 150, "output_tokens": 120}

    res = run_case(
        "case_01",
        llm_turn_caller=scripted_llm,
        cache_dir=tmp_path / "cache",
        trace_dir=tmp_path / "traces",
    )
    assert res["degraded"] is False
    assert res["tool_turns"] == 3
    assert len(res["corrections"]) == 1
    assert res["corrections"][0]["field"] == "primary.value"
    assert res["corrections"][0]["corrected_value"] == 9.0
    assert res["plan"].decision_metrics_json[0].primary.value == 9.0

    csv_row = plan_to_csv_row(res["plan"])
    assert csv_row["unallocated_budget_usd"] == "15"
    trace_lines = Path(res["trace_path"]).read_text(encoding="utf-8").splitlines()
    assert any('"event": "post_check_corrections"' in ln for ln in trace_lines)


def test_malformed_output_retries_then_degraded_fallback(tmp_path: Path) -> None:
    calls = 0

    def bad_llm(messages, tools, turn_idx):
        nonlocal calls
        calls += 1
        return {"content": "NOT VALID JSON {{{", "tool_calls": [], "input_tokens": 50, "output_tokens": 10}

    res = run_case(
        "case_01",
        llm_turn_caller=bad_llm,
        max_validation_retries=2,
        cache_dir=tmp_path / "cache",
        trace_dir=tmp_path / "traces",
    )
    # 1 initial attempt + 2 validation retries = 3 calls
    assert calls == 3
    assert res["degraded"] is True
    assert res["plan"].case_id == "case_01"
    assert res["plan"].unallocated_budget_usd == 180.0
    trace_text = Path(res["trace_path"]).read_text(encoding="utf-8")
    assert '"degraded": true' in trace_text
