"""Unit tests and post-cutoff invariance property test for code/metrics.py."""
from __future__ import annotations

import pytest

from metrics import allocation_headroom, compute_candidate_metrics, compute_case_metrics
from tools import EvidenceLedger, ToolContext


def _base_request(objective: str = "cost_per_outcome", **overrides) -> dict:
    req = {
        "case_id": "case_test",
        "campaign_id": "campaign_test",
        "question": "test",
        "as_of": "2026-06-05",
        "decision_deadline": "2026-06-07",
        "budget_usd": 200.0,
        "objective": objective,
        "success_event": "qual_ev",
        "outcome_value_usd": None,
        "incentive_cost_usd": None,
        "secondary_metric": "bad_rate",
        "secondary_operator": "<=",
        "secondary_limit_pct": 10.0,
    }
    req.update(overrides)
    return req


def _base_scope(eligible: bool = True, max_spend_usd: float | None = 150.0) -> dict:
    return {"scope_id": "scope_t", "eligible": eligible, "max_spend_usd": max_spend_usd}


def test_pooled_cost_per_outcome_and_secondary_not_ratio_average() -> None:
    req = _base_request("cost_per_outcome")
    scope = _base_scope()
    deliveries = [
        {"delivery_id": "d1", "impressions": 1000, "clicks": 50, "interactions": 80, "video_starts": None, "spend_usd": 100.0},
        {"delivery_id": "d2", "impressions": 1000, "clicks": 50, "interactions": 70, "video_starts": None, "spend_usd": 100.0},
    ]
    # d1: 100/2 = $50 CPO; d2: 100/8 = $12.50 CPO -> pooled 200/10 = $20.00 (NOT $31.25 avg)
    outcomes = [
        {"delivery_id": "d1", "event": "clicks_funnel", "stage": "funnel", "count": 50, "status": "confirmed", "source_id": "o0"},
        {"delivery_id": "d2", "event": "clicks_funnel", "stage": "funnel", "count": 40, "status": "confirmed", "source_id": "o0b"},
        {"delivery_id": "d1", "event": "qual_ev", "stage": "outcome", "count": 2, "status": "confirmed", "source_id": "o1", "measurement_definition": "def"},
        {"delivery_id": "d2", "event": "qual_ev", "stage": "outcome", "count": 8, "status": "confirmed", "source_id": "o2", "measurement_definition": "def"},
    ]
    # Secondary: d1 1/10 (10%), d2 2/90 (2.22%) -> pooled 3/100 = 3.0% (NOT 6.11% avg)
    secondary = [
        {"delivery_id": "d1", "metric": "bad_rate", "numerator": 1, "denominator": 10, "window_days": 7, "status": "confirmed", "source_id": "s1"},
        {"delivery_id": "d2", "metric": "bad_rate", "numerator": 2, "denominator": 90, "window_days": 7, "status": "confirmed", "source_id": "s2"},
    ]
    res = compute_candidate_metrics(req, scope, "ad_1", deliveries, outcomes, secondary)
    assert res["spend_usd"] == 200.0
    assert res["qualifying_outcomes"] == 10
    assert res["primary"]["value"] == 20.0
    assert res["primary"]["status"] == "confirmed"
    assert res["secondary"]["numerator"] == 3
    assert res["secondary"]["denominator"] == 100
    assert res["secondary"]["value"] == 3.0
    assert res["secondary"]["meets_limit"] is True
    assert res["funnel_stages"]["clicks_funnel"]["count"] == 90


def test_net_value_csv_and_prose_override() -> None:
    req = _base_request("net_value", outcome_value_usd=30.0, incentive_cost_usd=5.0)
    scope = _base_scope()
    deliveries = [{"delivery_id": "d1", "impressions": 500, "clicks": 20, "interactions": None, "video_starts": None, "spend_usd": 80.0}]
    outcomes = [{"delivery_id": "d1", "event": "qual_ev", "stage": "outcome", "count": 10, "status": "confirmed", "source_id": "o1"}]
    secondary = [{"delivery_id": "d1", "metric": "bad_rate", "numerator": 1, "denominator": 20, "window_days": 3, "status": "confirmed", "source_id": "s1"}]

    res = compute_candidate_metrics(req, scope, "ad_1", deliveries, outcomes, secondary)
    # 10 * (30 - 5) - 80 = 170
    assert res["primary"]["value"] == 170.0
    assert res["primary"]["unit"] == "USD"

    # Blank CSV outcome_value_usd -> unavailable unless prose override is passed
    req_blank = _base_request("net_value", outcome_value_usd=None, incentive_cost_usd=None)
    res_missing = compute_candidate_metrics(req_blank, scope, "ad_1", deliveries, outcomes, secondary)
    assert res_missing["primary"]["status"] == "unavailable"
    assert res_missing["primary"]["value"] is None

    res_override = compute_candidate_metrics(
        req_blank, scope, "ad_1", deliveries, outcomes, secondary, ad_unit_value_override=22.0
    )
    # 10 * 22 - 80 = 140
    assert res_override["primary"]["status"] == "confirmed"
    assert res_override["primary"]["value"] == 140.0


def test_max_confirmed_outcomes_and_gte_operator() -> None:
    req = _base_request("max_confirmed_outcomes", secondary_operator=">=", secondary_limit_pct=80.0)
    scope = _base_scope()
    deliveries = [{"delivery_id": "d1", "impressions": 500, "clicks": 20, "interactions": None, "video_starts": None, "spend_usd": 64.0}]
    outcomes = [{"delivery_id": "d1", "event": "qual_ev", "stage": "outcome", "count": 17, "status": "confirmed", "source_id": "o1"}]
    secondary = [{"delivery_id": "d1", "metric": "bad_rate", "numerator": 17, "denominator": 20, "window_days": 7, "status": "confirmed", "source_id": "s1"}]

    res = compute_candidate_metrics(req, scope, "ad_1", deliveries, outcomes, secondary)
    assert res["primary"]["value"] == 17
    assert res["primary"]["unit"] == "count"
    assert res["secondary"]["value"] == 85.0
    assert res["secondary"]["meets_limit"] is True


def test_pending_partial_and_zero_denominator_statuses() -> None:
    req = _base_request("cost_per_outcome")
    scope = _base_scope()
    deliveries = [{"delivery_id": "d1", "impressions": 100, "clicks": 5, "interactions": None, "video_starts": None, "spend_usd": 50.0}]

    # Pending outcome never becomes 0
    out_pending = [{"delivery_id": "d1", "event": "qual_ev", "stage": "outcome", "count": None, "status": "pending", "source_id": "o1"}]
    sec_pending = [{"delivery_id": "d1", "metric": "bad_rate", "numerator": None, "denominator": 10, "window_days": 7, "status": "pending", "source_id": "s1"}]
    r_pend = compute_candidate_metrics(req, scope, "ad_1", deliveries, out_pending, sec_pending)
    assert r_pend["qualifying_outcomes"] is None
    assert r_pend["primary"]["status"] == "pending" and r_pend["primary"]["value"] is None
    assert r_pend["secondary"]["status"] == "pending" and r_pend["secondary"]["value"] is None
    assert r_pend["secondary"]["denominator"] == 10
    assert r_pend["secondary"]["meets_limit"] is None
    assert r_pend["bookable"] is False

    # Partial window keeps partial_window status
    out_part = [{"delivery_id": "d1", "event": "qual_ev", "stage": "outcome", "count": 5, "status": "partial_window", "source_id": "o1"}]
    sec_part = [{"delivery_id": "d1", "metric": "bad_rate", "numerator": 1, "denominator": 20, "window_days": 7, "status": "partial_window", "source_id": "s1"}]
    r_part = compute_candidate_metrics(req, scope, "ad_1", deliveries, out_part, sec_part)
    assert r_part["primary"]["status"] == "partial_window"
    assert r_part["secondary"]["status"] == "partial_window"
    assert r_part["bookable"] is False

    # Zero outcomes for CPO and zero denominator for secondary -> unavailable
    out_zero = [{"delivery_id": "d1", "event": "qual_ev", "stage": "outcome", "count": 0, "status": "confirmed", "source_id": "o1"}]
    sec_zero = [{"delivery_id": "d1", "metric": "bad_rate", "numerator": 0, "denominator": 0, "window_days": 7, "status": "unavailable", "source_id": "s1"}]
    r_zero = compute_candidate_metrics(req, scope, "ad_1", deliveries, out_zero, sec_zero)
    assert r_zero["primary"]["status"] == "unavailable" and r_zero["primary"]["value"] is None
    assert r_zero["secondary"]["status"] == "unavailable" and r_zero["secondary"]["value"] is None


def test_allocation_headroom_capacity_and_caps() -> None:
    # remaining_capacity = 12 * $9.00 CPO = $108 -> ad_cap $55 binds
    h1 = allocation_headroom(
        scope_cap_usd=70.0,
        ad_cap_usd=55.0,
        remaining_capacity=12,
        observed_cost_per_outcome=9.0,
        remaining_budget_usd=180.0,
        eligible=True,
    )
    assert h1["remaining_capacity_usd"] == 108.0
    assert h1["max_sensible_spend_usd"] == 55.0
    assert h1["binding_constraints"] == ["ad_cap"]

    # remaining_capacity = 4 * $9.00 = $36 binds tighter than scope/ad/budget
    h2 = allocation_headroom(
        scope_cap_usd=70.0,
        ad_cap_usd=55.0,
        remaining_capacity=4,
        observed_cost_per_outcome=9.0,
        remaining_budget_usd=180.0,
        eligible=True,
    )
    assert h2["max_sensible_spend_usd"] == 36.0
    assert h2["binding_constraints"] == ["remaining_capacity"]

    # remaining_capacity = 0 -> $0
    h3 = allocation_headroom(70.0, None, 0, 9.0, 180.0, eligible=True)
    assert h3["max_sensible_spend_usd"] == 0.0

    # ineligible scope -> $0
    h4 = allocation_headroom(70.0, 55.0, 12, 9.0, 180.0, eligible=False)
    assert h4["max_sensible_spend_usd"] == 0.0
    assert h4["binding_constraints"] == ["ineligible_scope"]


@pytest.mark.parametrize("case_id", ["case_01", "case_03", "case_12", "case_636"])
def test_property_later_reports_leave_metrics_unchanged(case_id: str) -> None:
    base = ToolContext(ledger=EvidenceLedger(case_id=case_id))
    mem = base.clone_in_memory()
    base.close()
    try:
        before = compute_case_metrics(case_id, ctx=mem)
        as_of = before["as_of"]
        first_cand = before["candidates"][0]
        sid = first_cand["scope"]["scope_id"]
        aid = first_cand["ad_variant_id"]
        did = first_cand["delivery_ids"][0]
        ev = before["request"]["success_event"]
        sm = before["request"]["secondary_metric"]

        # Append later records strictly after as_of across all mutable report/limit tables
        mem.conn("delivery_report").execute(
            "INSERT INTO delivery_report VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("delivery_future", sid, "2099-01-01", 99999, 9999, 9999, 9999, 999.0, aid),
        )
        mem.conn("outcome_reports").execute(
            "INSERT INTO outcome_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("outcome-report_future", did, ev, "outcome", 9999, "2099-01-02", None, None),
        )
        mem.conn("secondary_reports").execute(
            "INSERT INTO secondary_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("secondary-report_future", did, sm, 99, 100, 7, "2099-01-03", None),
        )
        mem.conn("ad_limits").execute(
            "INSERT INTO ad_limits VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ad-limit_future", sid, aid, 1.0, 0, "2099-01-01", "2099-01-01", "Future cap"),
        )

        after = compute_case_metrics(case_id, ctx=mem)
        assert after == before
    finally:
        mem.close()
