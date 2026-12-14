"""Deterministic constraint validation for agent-produced plans.

Enforces eligible ads/placements, ad spending limits, secondary metric protection,
exact budget reconciliation, and strict JSON/CSV formatting.
"""
from __future__ import annotations

from typing import Any


def validate_plan(
    allocations: list[dict[str, Any]],
    unallocated_budget_usd: float,
    budget_usd: float,
    candidates: list[dict[str, Any]],
    scopes: list[dict[str, Any]],
    ad_limits: list[dict[str, Any]],
    decision_metrics: list[dict[str, Any]],
    as_of: str,
) -> dict[str, Any]:
    """Validate an agent plan against all deterministic constraints.

    Returns a dict with:
      - valid: bool
      - violations: list of violation strings
      - reconciled_unallocated: the correctly computed unallocated budget
      - allocation_total: sum of all allocations
    """
    violations: list[str] = []

    # Build lookup maps
    scope_map = {s["scope_id"]: s for s in scopes}
    limit_map: dict[tuple[str, str], dict[str, Any]] = {}
    for lim in ad_limits:
        limit_map[(lim["scope_id"], lim["ad_id"])] = lim

    cand_map: dict[tuple[str, str], dict[str, Any]] = {}
    for cand in candidates:
        cand_map[(cand["ad_variant_id"], cand["scope"]["scope_id"])] = cand

    # 1. Budget reconciliation
    allocation_total = round(sum(float(a.get("allocation_usd", 0) or 0) for a in allocations), 2)
    reconciled_unallocated = round(budget_usd - allocation_total, 2)

    if abs(reconciled_unallocated - float(unallocated_budget_usd)) > 1e-6:
        violations.append(
            f"Budget mismatch: allocations total ${allocation_total}, "
            f"unallocated reported ${unallocated_budget_usd}, "
            f"expected ${reconciled_unallocated}"
        )

    if reconciled_unallocated < -1e-6:
        violations.append(
            f"Over-allocated: allocations ${allocation_total} exceed budget ${budget_usd}"
        )

    if reconciled_unallocated > budget_usd + 1e-6:
        violations.append("Unallocated budget exceeds request budget")

    # 2. Eligibility and spend caps per allocation
    for alloc in allocations:
        aid = alloc.get("ad_variant_id")
        sid = alloc.get("scope", {}).get("scope_id") if isinstance(alloc.get("scope"), dict) else None
        amount = float(alloc.get("allocation_usd", 0) or 0)

        if not aid or not sid:
            violations.append(f"Allocation missing ad_variant_id or scope: {alloc}")
            continue

        # Eligibility
        scope = scope_map.get(sid)
        if scope is None:
            violations.append(f"Scope {sid} not found for case scopes")
            continue
        if not scope.get("eligible"):
            violations.append(f"Ineligible scope {sid} for ad {aid}")

        # Scope cap
        scope_cap = scope.get("max_spend_usd")
        if scope_cap is not None and amount > scope_cap + 1e-6:
            violations.append(
                f"Allocation ${amount} for ad {aid} in scope {sid} exceeds "
                f"scope cap ${scope_cap}"
            )

        # Ad limit
        limit = limit_map.get((sid, aid))
        if limit is not None:
            ad_cap = limit.get("max_spend_usd")
            if ad_cap is not None and amount > ad_cap + 1e-6:
                violations.append(
                    f"Allocation ${amount} for ad {aid} in scope {sid} exceeds "
                    f"ad cap ${ad_cap}"
                )
            rem_cap = limit.get("remaining_capacity")
            if rem_cap is not None and rem_cap <= 0 and amount > 0:
                violations.append(
                    f"Ad {aid} in scope {sid} has zero remaining capacity "
                    f"but received ${amount}"
                )

        # Candidate must be bookable
        cand = cand_map.get((aid, sid))
        if cand is not None and not cand.get("bookable"):
            reasons = []
            if not cand.get("scope_eligible"):
                reasons.append("ineligible scope")
            if cand.get("primary", {}).get("status") != "confirmed":
                reasons.append("primary not confirmed")
            if cand.get("secondary", {}).get("meets_limit") is not True:
                reasons.append("secondary limit not met")
            if cand.get("headroom", {}).get("max_sensible_spend_usd", 0) <= 0:
                reasons.append("no headroom")
            violations.append(
                f"Ad {aid} in scope {sid} allocated but not bookable: "
                f"{'; '.join(reasons)}"
            )

    # 3. Secondary metric protection for all decision metrics
    for dm in decision_metrics:
        sec = dm.get("secondary", {})
        meets = sec.get("meets_limit")
        if meets is False:
            aid = dm.get("ad_variant_id")
            sid = dm.get("scope", {}).get("scope_id")
            violations.append(
                f"Secondary limit violated for {aid} in {sid}: "
                f"{sec.get('name')} {sec.get('value')} {sec.get('operator')} "
                f"{sec.get('limit')}"
            )

    # 4. JSON/CSV formatting checks
    for i, alloc in enumerate(allocations):
        if "ad_variant_id" not in alloc:
            violations.append(f"Allocation {i} missing ad_variant_id")
        if "scope" not in alloc or "scope_id" not in alloc.get("scope", {}):
            violations.append(f"Allocation {i} missing scope.scope_id")
        if "allocation_usd" not in alloc:
            violations.append(f"Allocation {i} missing allocation_usd")

    valid = len(violations) == 0

    return {
        "valid": valid,
        "violations": violations,
        "reconciled_unallocated_usd": reconciled_unallocated,
        "allocation_total_usd": allocation_total,
    }
