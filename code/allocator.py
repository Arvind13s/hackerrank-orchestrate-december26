"""Deterministic allocation constraint checker and decision_metrics post-check reconciler."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from schemas import CampaignPlan, DecisionMetricItem, PrimaryMetric, ScopeRef, SecondaryMetric


def _extract_testing_allowance_usd(text: str) -> float | None:
    if not text:
        return None
    m = re.search(r"USD\s*([0-9]+(?:\.[0-9]+)?)", text, flags=re.IGNORECASE)
    if not m:
        m = re.search(r"\$\s*([0-9]+(?:\.[0-9]+)?)", text)
    return float(m.group(1)) if m else None


def propose_allocation(
    allocations: list[dict[str, Any]],
    computed_metrics: dict[str, Any],
    scopes: list[dict[str, Any]],
    brief: dict[str, Any] | None = None,
    proposed_test_cost_usd: float | None = None,
) -> dict[str, Any]:
    """Deterministically check proposed allocations against budget, caps, eligibility, and metric limits."""
    req = computed_metrics["request"]
    budget_usd = float(req["budget_usd"])
    objective = req["objective"]

    scope_map = {s["scope_id"]: s for s in scopes}
    cand_map = {
        (c["ad_variant_id"], c["scope"]["scope_id"]): c
        for c in computed_metrics["candidates"]
    }

    violations: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()
    scope_totals: dict[str, float] = defaultdict(float)
    total_allocated = 0.0

    for idx, item in enumerate(allocations):
        aid = item.get("ad_variant_id")
        sc = item.get("scope")
        sid = sc.get("scope_id") if isinstance(sc, dict) else item.get("scope_id")
        amt_raw = item.get("allocation_usd")

        if not aid or not sid:
            violations.append(f"Item {idx}: missing ad_variant_id or scope_id.")
            continue
        try:
            amt = float(amt_raw)
        except (TypeError, ValueError):
            violations.append(f"Item {idx} ({aid}, {sid}): non-numeric allocation_usd={amt_raw!r}.")
            continue

        if amt < 0:
            violations.append(f"({aid}, {sid}): negative allocation_usd={amt}.")
            continue
        if amt == 0:
            violations.append(f"({aid}, {sid}): zero-dollar allocation should be omitted from allocations_json.")
            continue

        pair = (aid, sid)
        if pair in seen_pairs:
            violations.append(f"({aid}, {sid}): duplicate allocation entry.")
            continue
        seen_pairs.add(pair)

        sc_obj = scope_map.get(sid)
        if sc_obj is None:
            violations.append(f"({aid}, {sid}): unknown scope_id for this case.")
            continue
        if not sc_obj["eligible"]:
            violations.append(f"({aid}, {sid}): scope is ineligible (eligible=false).")

        cand = cand_map.get(pair)
        if cand is None:
            violations.append(f"({aid}, {sid}): no visible delivery evidence by as_of={req['as_of']}.")
            continue

        p = cand["primary"]
        s = cand["secondary"]
        if p["status"] != "confirmed":
            violations.append(f"({aid}, {sid}): primary metric status is '{p['status']}', not 'confirmed'.")
        if s["status"] != "confirmed":
            violations.append(f"({aid}, {sid}): secondary metric status is '{s['status']}', not 'confirmed'.")
        elif s["meets_limit"] is not True:
            violations.append(
                f"({aid}, {sid}): secondary metric {s['name']}={s['value']}% fails {s['operator']} {s['limit']}%."
            )
        if objective == "net_value" and (p["value"] is None or float(p["value"]) <= 0):
            violations.append(f"({aid}, {sid}): net_value={p['value']} is not positive.")

        max_sensible = float(cand["headroom"]["max_sensible_spend_usd"])
        if amt > max_sensible + 1e-6:
            violations.append(
                f"({aid}, {sid}): allocation ${amt} exceeds headroom ${max_sensible} "
                f"(binding={cand['headroom']['binding_constraints']})."
            )

        scope_totals[sid] += amt
        total_allocated += amt

    for sid, stot in scope_totals.items():
        sc_obj = scope_map.get(sid)
        if sc_obj and sc_obj["max_spend_usd"] is not None:
            sc_cap = float(sc_obj["max_spend_usd"])
            if stot > sc_cap + 1e-6:
                violations.append(
                    f"Scope {sid}: combined allocation ${round(stot, 2)} exceeds scope cap ${sc_cap}."
                )

    total_allocated = round(total_allocated, 2)
    if total_allocated > budget_usd + 1e-6:
        violations.append(
            f"Total allocation ${total_allocated} exceeds request budget ${budget_usd}."
        )

    unallocated = round(max(0.0, budget_usd - total_allocated), 2)
    if proposed_test_cost_usd is not None:
        if proposed_test_cost_usd > unallocated + 1e-6:
            violations.append(
                f"Proposed test cost ${proposed_test_cost_usd} exceeds remaining unallocated budget ${unallocated}."
            )
        if brief is not None:
            ta = _extract_testing_allowance_usd(brief.get("testing_allowance", ""))
            if ta is not None and proposed_test_cost_usd > ta + 1e-6:
                violations.append(
                    f"Proposed test cost ${proposed_test_cost_usd} exceeds brief testing allowance ${ta}."
                )

    return {
        "valid": len(violations) == 0,
        "violations": violations,
        "total_allocated_usd": total_allocated,
        "unallocated_budget_usd": unallocated,
        "budget_usd": budget_usd,
        "scope_totals": {k: round(v, 2) for k, v in scope_totals.items()},
    }


def _close_num(a: float | int | None, b: float | int | None) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= 0.015


def reconcile_decision_metrics(
    plan: CampaignPlan,
    computed_metrics: dict[str, Any],
) -> tuple[CampaignPlan, list[dict[str, Any]]]:
    """Post-check every number in plan.decision_metrics_json against computed_metrics and overwrite mismatches."""
    cand_map = {
        (c["ad_variant_id"], c["scope"]["scope_id"]): c
        for c in computed_metrics["candidates"]
    }
    corrections: list[dict[str, Any]] = []
    updated_dms: list[DecisionMetricItem] = []

    for dm in plan.decision_metrics_json:
        key = (dm.ad_variant_id, dm.scope.scope_id)
        cand = cand_map.get(key)
        if cand is None:
            updated_dms.append(dm)
            continue

        cp = cand["primary"]
        cs = cand["secondary"]
        new_dm = dm.model_copy(deep=True)

        if dm.spend_usd is not None and not _close_num(dm.spend_usd, cand["spend_usd"]):
            corrections.append(
                {
                    "ad_variant_id": dm.ad_variant_id,
                    "scope_id": dm.scope.scope_id,
                    "field": "spend_usd",
                    "model_value": dm.spend_usd,
                    "corrected_value": cand["spend_usd"],
                }
            )
            new_dm.spend_usd = cand["spend_usd"]

        if dm.qualifying_outcomes is not None and dm.qualifying_outcomes != cand["qualifying_outcomes"]:
            corrections.append(
                {
                    "ad_variant_id": dm.ad_variant_id,
                    "scope_id": dm.scope.scope_id,
                    "field": "qualifying_outcomes",
                    "model_value": dm.qualifying_outcomes,
                    "corrected_value": cand["qualifying_outcomes"],
                }
            )
            new_dm.qualifying_outcomes = cand["qualifying_outcomes"]

        if dm.primary.status != cp["status"]:
            corrections.append(
                {
                    "ad_variant_id": dm.ad_variant_id,
                    "scope_id": dm.scope.scope_id,
                    "field": "primary.status",
                    "model_value": dm.primary.status,
                    "corrected_value": cp["status"],
                }
            )
        if not _close_num(dm.primary.value, cp["value"]):
            corrections.append(
                {
                    "ad_variant_id": dm.ad_variant_id,
                    "scope_id": dm.scope.scope_id,
                    "field": "primary.value",
                    "model_value": dm.primary.value,
                    "corrected_value": cp["value"],
                }
            )
        new_dm.primary = PrimaryMetric(
            name=cp["name"],
            value=cp["value"],
            unit=cp["unit"],
            status=cp["status"],
        )

        if dm.secondary.status != cs["status"]:
            corrections.append(
                {
                    "ad_variant_id": dm.ad_variant_id,
                    "scope_id": dm.scope.scope_id,
                    "field": "secondary.status",
                    "model_value": dm.secondary.status,
                    "corrected_value": cs["status"],
                }
            )
        if not _close_num(dm.secondary.value, cs["value"]):
            corrections.append(
                {
                    "ad_variant_id": dm.ad_variant_id,
                    "scope_id": dm.scope.scope_id,
                    "field": "secondary.value",
                    "model_value": dm.secondary.value,
                    "corrected_value": cs["value"],
                }
            )
        if dm.secondary.meets_limit != cs["meets_limit"]:
            corrections.append(
                {
                    "ad_variant_id": dm.ad_variant_id,
                    "scope_id": dm.scope.scope_id,
                    "field": "secondary.meets_limit",
                    "model_value": dm.secondary.meets_limit,
                    "corrected_value": cs["meets_limit"],
                }
            )
        if dm.secondary.numerator is not None and dm.secondary.numerator != cs["numerator"]:
            corrections.append(
                {
                    "ad_variant_id": dm.ad_variant_id,
                    "scope_id": dm.scope.scope_id,
                    "field": "secondary.numerator",
                    "model_value": dm.secondary.numerator,
                    "corrected_value": cs["numerator"],
                }
            )
        if dm.secondary.denominator is not None and dm.secondary.denominator != cs["denominator"]:
            corrections.append(
                {
                    "ad_variant_id": dm.ad_variant_id,
                    "scope_id": dm.scope.scope_id,
                    "field": "secondary.denominator",
                    "model_value": dm.secondary.denominator,
                    "corrected_value": cs["denominator"],
                }
            )

        new_dm.secondary = SecondaryMetric(
            name=cs["name"],
            value=cs["value"],
            unit=cs["unit"],
            status=cs["status"],
            operator=cs["operator"],
            limit=cs["limit"],
            meets_limit=cs["meets_limit"],
            numerator=cs["numerator"] if dm.secondary.numerator is not None else None,
            denominator=cs["denominator"] if dm.secondary.denominator is not None else None,
        )
        updated_dms.append(new_dm)

    # Also ensure unallocated_budget_usd reconciles strictly from allocations_json
    budget_usd = float(computed_metrics["request"]["budget_usd"])
    alloc_sum = round(sum(a.allocation_usd for a in plan.allocations_json), 2)
    expected_unalloc = round(max(0.0, budget_usd - alloc_sum), 2)
    if not _close_num(plan.unallocated_budget_usd, expected_unalloc):
        corrections.append(
            {
                "ad_variant_id": "*",
                "scope_id": "*",
                "field": "unallocated_budget_usd",
                "model_value": plan.unallocated_budget_usd,
                "corrected_value": expected_unalloc,
            }
        )

    reconciled = plan.model_copy(
        update={
            "decision_metrics_json": updated_dms,
            "unallocated_budget_usd": expected_unalloc,
        }
    )
    return reconciled, corrections
