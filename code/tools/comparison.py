"""A/B comparison analysis and test proposal tools.

Analyzes completed A/B tests from ab_tests.sqlite when they exist, or explicitly
proposes a concrete next A/B test when evidence is insufficient.
"""
from __future__ import annotations

from typing import Any

from tools.db import ToolContext, get_default_context


def analyze_comparisons(
    ab_tests: dict[str, Any],
    case_metrics: dict[str, Any],
    request: dict[str, Any],
    brief: dict[str, Any] | None,
    ctx: ToolContext | None = None,
    available_for_test_usd: float | None = None,
) -> dict[str, Any]:
    """Analyze completed A/B tests and propose new tests when evidence is insufficient.

    Returns a dict with:
      - comparisons: list of comparison_json objects (status analyzed or proposed)
      - source_ids: list of source IDs cited
    """
    c = ctx or get_default_context()
    source_ids: list[str] = []
    comparisons: list[dict[str, Any]] = []

    candidates = case_metrics.get("candidates", [])
    case_id = case_metrics.get("case_id", "")

    completed = ab_tests.get("comparisons", [])
    for comp in completed:
        comp_id = comp["comparison_id"]
        source_ids.append(comp_id)

        arms = comp.get("arms", [])
        arm_names: list[str] = []
        arm_details: list[dict[str, Any]] = []
        for arm in arms:
            aid = arm["arm_id"]
            arm_names.append(aid)
            arm_deliveries = arm.get("deliveries", [])
            arm_spend = round(sum(float(d["spend_usd"]) for d in arm_deliveries), 2)
            arm_del_ids = [d["delivery_id"] for d in arm_deliveries]
            source_ids.extend(arm_del_ids)

            # Pool qualifying outcomes for this arm's deliveries from candidates
            arm_outcomes = 0
            for cand in candidates:
                if any(did in cand["delivery_ids"] for did in arm_del_ids):
                    arm_outcomes += cand.get("qualifying_outcomes") or 0

            arm_cpo = (
                round(arm_spend / arm_outcomes, 2) if arm_outcomes > 0 else None
            )
            arm_details.append(
                {
                    "arm_id": aid,
                    "spend_usd": arm_spend,
                    "qualifying_outcomes": arm_outcomes,
                    "cost_per_outcome": arm_cpo,
                    "delivery_ids": arm_del_ids,
                }
            )

        finding = _build_ab_finding(comp, arm_details, request)
        comparisons.append(
            {
                "status": "analyzed",
                "comparison_id": comp_id,
                "arms": arm_names,
                "varied": [comp.get("changed_element", "")],
                "held_fixed": [comp.get("held_fixed", "")],
                "finding": finding,
                "arm_details": arm_details,
            }
        )

    # If no completed tests and there are multiple bookable candidates with
    # different creatives, propose a concrete next A/B test.
    if not completed:
        proposed = _propose_test(candidates, request, brief, available_for_test_usd=available_for_test_usd)
        if proposed:
            comparisons.append(proposed)
            source_ids.extend(proposed.get("source_ids", []))

    c.ledger.record(
        "analyze_comparisons",
        {"case_id": case_id},
        sorted(set(source_ids)),
    )

    return {
        "comparisons": comparisons,
        "source_ids": sorted(set(source_ids)),
    }


def _build_ab_finding(
    comp: dict[str, Any],
    arm_details: list[dict[str, Any]],
    request: dict[str, Any],
) -> str:
    """Build a human-readable finding string for an analyzed comparison."""
    if len(arm_details) < 2:
        return "Insufficient arm data for comparison."

    a1, a2 = arm_details[0], arm_details[1]
    sec_metric = request["secondary_metric"]
    sec_op = request["secondary_operator"]
    sec_limit = request["secondary_limit_pct"]

    parts = []
    if a1["cost_per_outcome"] is not None and a2["cost_per_outcome"] is not None:
        cheaper = a1 if a1["cost_per_outcome"] < a2["cost_per_outcome"] else a2
        costlier = a2 if cheaper is a1 else a1
        parts.append(
            f"{cheaper['arm_id']} was cheaper at ${cheaper['cost_per_outcome']} "
            f"per {request['success_event']}, {costlier['arm_id']} cost "
            f"${costlier['cost_per_outcome']}"
        )
    elif a1["cost_per_outcome"] is not None:
        parts.append(
            f"{a1['arm_id']} cost ${a1['cost_per_outcome']} per "
            f"{request['success_event']}; {a2['arm_id']} had no qualifying outcomes"
        )
    elif a2["cost_per_outcome"] is not None:
        parts.append(
            f"{a2['arm_id']} cost ${a2['cost_per_outcome']} per "
            f"{request['success_event']}; {a1['arm_id']} had no qualifying outcomes"
        )
    else:
        parts.append("Neither arm had qualifying outcomes")

    parts.append(
        f"secondary check: {sec_metric} {sec_op} {sec_limit}%"
    )
    return ". ".join(parts) + "."


def _propose_test(
    candidates: list[dict[str, Any]],
    request: dict[str, Any],
    brief: dict[str, Any] | None,
    available_for_test_usd: float | None = None,
) -> dict[str, Any] | None:
    """Propose a concrete next A/B test when no completed test exists.

    Only proposes when there are at least two bookable candidates with different
    ad variants that could be tested head-to-head.
    """
    bookable = [c for c in candidates if c.get("bookable")]
    if len(bookable) < 2:
        return None

    # Take the top two bookable candidates with different ad variants
    seen_ads: set[str] = set()
    test_ads: list[dict[str, Any]] = []
    for cand in bookable:
        aid = cand["ad_variant_id"]
        if aid not in seen_ads:
            seen_ads.add(aid)
            test_ads.append(cand)
        if len(test_ads) >= 2:
            break

    if len(test_ads) < 2:
        return None

    cand_a, cand_b = test_ads[0], test_ads[1]
    scope_a = cand_a["scope"]["scope_id"]
    scope_b = cand_b["scope"]["scope_id"]

    budget = float(request["budget_usd"])
    remaining_after_rollout = available_for_test_usd if available_for_test_usd is not None else budget
    est_cost_per_arm = round(min(cand_a.get("spend_usd", 0), cand_b.get("spend_usd", 0)) * 0.5, 2)
    if est_cost_per_arm <= 0:
        est_cost_per_arm = 25.0  # default minimum test spend
    total_est = round(est_cost_per_arm * 2, 2)
    fits_budget = total_est <= remaining_after_rollout

    sec_metric = request["secondary_metric"]
    sec_op = request["secondary_operator"]
    sec_limit = request["secondary_limit_pct"]

    decision_rule = (
        f"Switch to {cand_b['ad_variant_id']} if it lowers cost per "
        f"{request['success_event']} versus {cand_a['ad_variant_id']} and "
        f"{sec_metric} {sec_op} {sec_limit}% after both arms settle."
    )

    return {
        "status": "proposed",
        "comparison_id": None,
        "arms": [cand_a["ad_variant_id"], cand_b["ad_variant_id"]],
        "varied": ["creative variant"],
        "held_fixed": [
            "audience",
            "copy",
            "CTA",
            "offer",
            "placement",
            f"{scope_a} versus {scope_b} market",
        ],
        "decision_rule": decision_rule,
        "estimated_cost_usd": total_est,
        "available_for_test_usd": round(remaining_after_rollout, 2),
        "fits_budget": fits_budget,
        "source_ids": [cand_a["source_ids"][0] if cand_a.get("source_ids") else cand_a["ad_variant_id"],
                       cand_b["source_ids"][0] if cand_b.get("source_ids") else cand_b["ad_variant_id"]],
    }
