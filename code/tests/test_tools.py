"""Unit tests for deterministic retrieval tools, cutoff isolation, and evidence ledger."""
from __future__ import annotations

from pathlib import Path

import pytest

from tools import (
    EvidenceLedger,
    ToolContext,
    get_ab_tests,
    get_brief,
    get_deliveries,
    get_limits,
    get_outcomes,
    get_peers,
    get_request,
    get_secondary,
    get_video_segments,
    list_ads,
    list_scopes,
)


@pytest.fixture()
def mem_ctx():
    """Provide an isolated copied in-memory ToolContext for mutation/cutoff tests."""
    base = ToolContext(ledger=EvidenceLedger())
    cloned = base.clone_in_memory()
    base.close()
    try:
        yield cloned
    finally:
        cloned.close()


def test_get_request_and_ledger(mem_ctx: ToolContext) -> None:
    req = get_request("case_01", ctx=mem_ctx)
    assert req["source_id"] == "case_01"
    assert req["campaign_id"] == "campaign_03"
    assert req["as_of"] == "2026-06-05"
    assert req["budget_usd"] == 180.0
    assert req["secondary_limit_pct"] == 10.0
    assert "case_01" in mem_ctx.ledger.source_ids()


def test_get_brief_structural_and_llm_fallback(tmp_path: Path, mem_ctx: ToolContext) -> None:
    brief = get_brief("campaign_03", ctx=mem_ctx)
    assert brief["source_id"] == "campaign_03"
    assert brief["extraction_mode"] == "structural"
    assert brief["missing_fields"] == []
    assert "Starbucks" in brief["title"]
    assert "USD 580" in brief["total_budget"]

    # Missing Budget section triggers schema-validated LLM fallback
    partial_md = tmp_path / "partial.md"
    partial_md.write_text(
        "# Demo · Title\n\n- **Campaign ID** `campaign_99`\n\n## What the campaign is about\n\nTest goal.\n",
        encoding="utf-8",
    )
    called = []

    def fake_llm(prompt: str) -> dict:
        called.append(prompt)
        return {
            "campaign_id": "campaign_99",
            "title": "Demo · Title",
            "goal": "Test goal.",
            "audience": "Test audience.",
            "primary_metric": "Cost per test",
            "qualifying_outcome": "One test outcome",
            "total_budget": "USD 100",
            "testing_allowance": "USD 50",
            "decision_deadline": "Within 2 days",
            "missing_sections": [],
        }

    mem_ctx.llm_caller = fake_llm
    fb = get_brief("campaign_99", ctx=mem_ctx, brief_path=partial_md)
    assert len(called) == 1
    assert fb["extraction_mode"] == "structural+llm_fallback"
    assert fb["total_budget"] == "USD 100"
    assert fb["missing_fields"] == []


def test_list_scopes_and_ads_carousel(mem_ctx: ToolContext) -> None:
    sc = list_scopes("case_03", ctx=mem_ctx)
    elig_map = {s["scope_id"]: s["eligible"] for s in sc["scopes"]}
    assert elig_map["scope_76"] is True
    assert elig_map["scope_50"] is False

    ads_res = list_ads("campaign_07", source="campaign", ctx=mem_ctx)
    ad36 = next(a for a in ads_res["ads"] if a["ad_id"] == "ad_36")
    assert len(ad36["media_paths"]) == 8

    peer_res = list_ads("case_01", source="peer", ctx=mem_ctx)
    assert [a["ad_id"] for a in peer_res["ads"]] == ["ad_17"]


def test_get_deliveries_cutoff_later_delivery_ignored(mem_ctx: ToolContext) -> None:
    before = get_deliveries("case_01", "2026-06-05", ctx=mem_ctx)
    assert len(before["deliveries"]) == 4

    # Insert post-cutoff delivery into copied in-memory DB
    mem_ctx.conn("delivery_report").execute(
        "INSERT INTO delivery_report VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("delivery_9999", "scope_110", "2026-06-06", 9999, 500, 500, 500, 50.0, "ad_12"),
    )
    after = get_deliveries("case_01", "2026-06-05", ctx=mem_ctx)
    assert after["deliveries"] == before["deliveries"]


def test_get_outcomes_status_and_later_report_ignored(mem_ctx: ToolContext) -> None:
    # Real case_01 outcomes
    before = get_outcomes(
        ["delivery_01", "delivery_02", "delivery_03", "delivery_04"],
        "2026-06-05",
        event="first_fulfilled_attributed_app_order",
        ctx=mem_ctx,
    )
    by_del = {o["delivery_id"]: o for o in before["outcomes"]}
    assert by_del["delivery_01"]["count"] == 12
    assert by_del["delivery_01"]["status"] == "confirmed"

    # Insert a later outcome report after as_of; must NOT change answer
    mem_ctx.conn("outcome_reports").execute(
        "INSERT INTO outcome_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("outcome-report_9999", "delivery_01", "first_fulfilled_attributed_app_order", "outcome", 999, "2026-06-06", None, None),
    )
    after = get_outcomes(
        ["delivery_01", "delivery_02", "delivery_03", "delivery_04"],
        "2026-06-05",
        event="first_fulfilled_attributed_app_order",
        ctx=mem_ctx,
    )
    assert after["outcomes"] == before["outcomes"]

    # Synthetic pending, partial_window, and unavailable checks
    mem_ctx.conn("outcome_reports").execute(
        "INSERT INTO outcome_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("outcome-report_9998", "delivery_01", "test_pending_ev", "outcome", None, "2026-06-04", "2026-06-09", None),
    )
    mem_ctx.conn("outcome_reports").execute(
        "INSERT INTO outcome_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("outcome-report_9997", "delivery_02", "test_pending_ev", "outcome", 5, "2026-06-04", None, "Partial window coverage"),
    )
    res = get_outcomes(["delivery_01", "delivery_02", "delivery_03"], "2026-06-05", event="test_pending_ev", ctx=mem_ctx)
    m = {o["delivery_id"]: o for o in res["outcomes"]}
    assert m["delivery_01"]["status"] == "pending" and m["delivery_01"]["count"] is None
    assert m["delivery_02"]["status"] == "partial_window" and m["delivery_02"]["count"] == 5
    assert m["delivery_03"]["status"] == "unavailable" and m["delivery_03"]["count"] is None


def test_get_secondary_statuses_and_later_report_ignored(mem_ctx: ToolContext) -> None:
    # In dataset, delivery_04 has secondary-report_04 (pending on 2026-06-05) AND secondary-report_05 (settled on 2026-06-08)
    res = get_secondary(
        ["delivery_01", "delivery_04"],
        "2026-06-05",
        metric="seven_day_uninstall_rate",
        ctx=mem_ctx,
    )
    by_del = {r["delivery_id"]: r for r in res["secondary_reports"]}
    assert by_del["delivery_01"]["status"] == "confirmed"
    assert by_del["delivery_01"]["value_pct"] == 12.0
    assert by_del["delivery_04"]["status"] == "pending"
    assert by_del["delivery_04"]["source_id"] == "secondary-report_04"
    assert by_del["delivery_04"]["value_pct"] is None

    # Insert an even later report; answer at 2026-06-05 must stay identical
    mem_ctx.conn("secondary_reports").execute(
        "INSERT INTO secondary_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("secondary-report_9999", "delivery_01", "seven_day_uninstall_rate", 0, 25, 7, "2026-06-07", None),
    )
    res2 = get_secondary(
        ["delivery_01", "delivery_04"],
        "2026-06-05",
        metric="seven_day_uninstall_rate",
        ctx=mem_ctx,
    )
    assert res2["secondary_reports"] == res["secondary_reports"]

    # Zero denominator -> unavailable; window_days > elapsed -> partial_window
    mem_ctx.conn("secondary_reports").execute(
        "INSERT INTO secondary_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("secondary-report_9998", "delivery_02", "zero_den_metric", 0, 0, 7, "2026-06-04", None),
    )
    mem_ctx.conn("secondary_reports").execute(
        "INSERT INTO secondary_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("secondary-report_9997", "delivery_02", "short_win_metric", 1, 10, 14, "2026-06-04", None),
    )
    z = get_secondary(["delivery_02"], "2026-06-05", metric="zero_den_metric", ctx=mem_ctx)["secondary_reports"][0]
    p = get_secondary(["delivery_02"], "2026-06-05", metric="short_win_metric", ctx=mem_ctx)["secondary_reports"][0]
    assert z["status"] == "unavailable"
    assert p["status"] == "partial_window" and p["value_pct"] == 10.0


def test_get_limits_cutoff_and_later_limit_ignored(mem_ctx: ToolContext) -> None:
    before = get_limits("case_01", "2026-06-05", ctx=mem_ctx)
    assert len(before["ad_limits"]) == 1
    assert before["ad_limits"][0]["limit_id"] == "ad-limit_01"
    assert before["ad_limits"][0]["max_spend_usd"] == 55.0

    # Insert future effective_on and future reported_on limits
    mem_ctx.conn("ad_limits").execute(
        "INSERT INTO ad_limits VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("ad-limit_9998", "scope_110", "ad_12", 10.0, None, "2026-06-06", "2026-06-05", "Future effective date"),
    )
    mem_ctx.conn("ad_limits").execute(
        "INSERT INTO ad_limits VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("ad-limit_9999", "scope_110", "ad_12", 20.0, None, "2026-06-05", "2026-06-06", "Future reported date"),
    )
    after = get_limits("case_01", "2026-06-05", ctx=mem_ctx)
    assert after == before


def test_get_ab_tests_cutoff_and_later_test_ignored(mem_ctx: ToolContext) -> None:
    before = get_ab_tests("case_01", "2026-06-05", ctx=mem_ctx)
    assert len(before["comparisons"]) == 1
    assert before["comparisons"][0]["comparison_id"] == "ab-test_01"
    assert len(before["comparisons"][0]["arms"]) == 2

    mem_ctx.conn("ab_tests").execute(
        "INSERT INTO ab_tests VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("ab-test_9999", "arm_01", "delivery_03", "Random", "Test", "Fixed", "2026-06-06"),
    )
    after = get_ab_tests("case_01", "2026-06-05", ctx=mem_ctx)
    assert after == before


def test_get_video_segments_formatting_and_cutoff(mem_ctx: ToolContext) -> None:
    before = get_video_segments("delivery_03", as_of="2026-06-05", ctx=mem_ctx)
    seg2 = next(s for s in before["segments"] if s["segment_report_id"] == "video-segment_02")
    assert seg2["start_mm_ss"] == "00:03"
    assert seg2["end_mm_ss"] == "00:04"
    assert seg2["time_range_mm_ss"] == "00:03–00:04"

    mem_ctx.conn("video_segment_metrics").execute(
        "INSERT INTO video_segment_metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("video-segment_9999", "delivery_03", 0, 1000, 100, 90, 5, "2026-06-06"),
    )
    after = get_video_segments("delivery_03", as_of="2026-06-05", ctx=mem_ctx)
    assert after == before


def test_get_peers_comparability_and_later_report_ignored(mem_ctx: ToolContext) -> None:
    before = get_peers("case_01", as_of="2026-06-05", ctx=mem_ctx)
    by_del = {p["delivery"]["delivery_id"]: p for p in before["peers"]}
    assert by_del["delivery_724"]["comparability_status"] == "comparable"
    assert by_del["delivery_725"]["comparability_status"] == "not comparable"
    assert by_del["delivery_2218"]["comparability_status"] == "not comparable"

    mem_ctx.conn("outcome_reports").execute(
        "INSERT INTO outcome_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("outcome-report_9996", "delivery_724", "first_fulfilled_attributed_app_order", "outcome", 999, "2026-06-06", None, None),
    )
    after = get_peers("case_01", as_of="2026-06-05", ctx=mem_ctx)
    assert after["peers"] == before["peers"]

    # case_33 Meesho peer must be marked not comparable
    p33 = get_peers("case_33", as_of="2026-11-18", ctx=mem_ctx)
    assert all(p["comparability_status"] == "not comparable" for p in p33["peers"])


def test_ledger_citation_validation(mem_ctx: ToolContext) -> None:
    get_request("case_01", ctx=mem_ctx)
    get_limits("case_01", "2026-06-05", ctx=mem_ctx)
    missing_ok = mem_ctx.ledger.validate_citations(
        [{"source_id": "case_01"}, {"source_id": "ad-limit_01"}]
    )
    assert missing_ok == []
    missing_bad = mem_ctx.ledger.validate_citations(
        [{"source_id": "case_01"}, {"source_id": "outcome-report_999999"}]
    )
    assert missing_bad == ["outcome-report_999999"]
