"""Deterministic metric aggregation, status checks, and allocation headroom calculator."""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

# Ensure flat imports work when invoked as `python code/metrics.py`
CODE_ROOT = Path(__file__).resolve().parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from config import DATASET_DIR  # noqa: E402
from tools import (  # noqa: E402
    EvidenceLedger,
    ToolContext,
    get_deliveries,
    get_limits,
    get_outcomes,
    get_request,
    get_secondary,
    list_scopes,
)


def _pool_status(statuses: list[str]) -> str:
    """Resolve pooled status across deliveries; never downgrade pending/unavailable."""
    if not statuses or any(s == "unavailable" for s in statuses):
        return "unavailable"
    if any(s == "pending" for s in statuses):
        return "pending"
    if any(s == "partial_window" for s in statuses):
        return "partial_window"
    return "confirmed"


def _check_limit(value: float, operator: str, limit_pct: float) -> bool:
    if operator == "<=":
        return value <= limit_pct + 1e-9
    if operator == "<":
        return value < limit_pct - 1e-9
    if operator == ">=":
        return value >= limit_pct - 1e-9
    if operator == ">":
        return value > limit_pct + 1e-9
    raise ValueError(f"Unsupported secondary operator: {operator}")


def allocation_headroom(
    scope_cap_usd: float | None,
    ad_cap_usd: float | None,
    remaining_capacity: int | None,
    observed_cost_per_outcome: float | None,
    remaining_budget_usd: float,
    eligible: bool = True,
    per_unit_value_usd: float | None = None,
) -> dict[str, Any]:
    """Compute max sensible spend = min(scope cap, ad cap, remaining_capacity in USD, budget).

    Capacity conversion:
    - If `remaining_capacity == 0`, capacity headroom is `$0.0`.
    - If `remaining_capacity > 0`, convert integer outcome/unit capacity into USD using
      `observed_cost_per_outcome` (`spend_usd / qualifying_outcomes`) when confirmed and > 0,
      or `per_unit_value_usd` as fallback if supplied (`remaining_capacity * unit_cost`).
    - If neither unit cost is available for `remaining_capacity > 0`, capacity dollar cap
      is left unbounded (`None`) rather than inventing a conversion rate.
    """
    if not eligible:
        return {
            "max_sensible_spend_usd": 0.0,
            "remaining_capacity_usd": 0.0 if remaining_capacity == 0 else None,
            "binding_constraints": ["ineligible_scope"],
        }

    rem_cap_usd: float | None = None
    if remaining_capacity is not None:
        if remaining_capacity <= 0:
            rem_cap_usd = 0.0
        else:
            unit_cost = (
                observed_cost_per_outcome
                if (observed_cost_per_outcome is not None and observed_cost_per_outcome > 0)
                else (per_unit_value_usd if (per_unit_value_usd is not None and per_unit_value_usd > 0) else None)
            )
            if unit_cost is not None:
                rem_cap_usd = round(remaining_capacity * unit_cost, 2)

    candidates: list[tuple[str, float]] = [("budget", max(0.0, float(remaining_budget_usd)))]
    if scope_cap_usd is not None:
        candidates.append(("scope_cap", max(0.0, float(scope_cap_usd))))
    if ad_cap_usd is not None:
        candidates.append(("ad_cap", max(0.0, float(ad_cap_usd))))
    if rem_cap_usd is not None:
        candidates.append(("remaining_capacity", max(0.0, float(rem_cap_usd))))

    min_val = min(v for _, v in candidates)
    binding = [name for name, v in candidates if abs(v - min_val) <= 1e-9]
    return {
        "max_sensible_spend_usd": round(min_val, 2),
        "remaining_capacity_usd": rem_cap_usd,
        "binding_constraints": binding,
    }


def compute_candidate_metrics(
    request: dict[str, Any],
    scope: dict[str, Any],
    ad_id: str,
    deliveries: list[dict[str, Any]],
    outcomes_all: list[dict[str, Any]],
    secondary_rows: list[dict[str, Any]],
    ad_limit: dict[str, Any] | None = None,
    ad_unit_value_override: float | None = None,
) -> dict[str, Any]:
    """Compute pooled metrics, primary/secondary checks, and headroom for one (ad_id, scope_id)."""
    as_of = request["as_of"]
    objective = request["objective"]
    success_event = request["success_event"]
    sec_metric = request["secondary_metric"]
    sec_op = request["secondary_operator"]
    sec_limit = float(request["secondary_limit_pct"])
    budget_usd = float(request["budget_usd"])

    # Pool basic delivery counts & spend across deliveries (never average ratios)
    spend_usd = round(sum(float(d["spend_usd"]) for d in deliveries), 2)
    impressions = sum(int(d["impressions"]) for d in deliveries)
    clicks = sum(int(d["clicks"]) for d in deliveries)
    interactions_vals = [d["interactions"] for d in deliveries if d["interactions"] is not None]
    interactions = sum(int(v) for v in interactions_vals) if interactions_vals else None
    vstarts_vals = [d["video_starts"] for d in deliveries if d["video_starts"] is not None]
    video_starts = sum(int(v) for v in vstarts_vals) if vstarts_vals else None

    del_ids = [d["delivery_id"] for d in deliveries]
    outcomes_by_del: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for o in outcomes_all:
        outcomes_by_del[o["delivery_id"]].append(o)

    # Pool funnel stages across deliveries
    funnel_totals: dict[str, dict[str, Any]] = {}
    funnel_events = sorted(
        {o["event"] for did in del_ids for o in outcomes_by_del[did] if o.get("stage") == "funnel"}
    )
    for fev in funnel_events:
        rows = [
            next((o for o in outcomes_by_del[did] if o["event"] == fev), None)
            for did in del_ids
        ]
        f_statuses = [r["status"] if r is not None else "unavailable" for r in rows]
        f_status = _pool_status(f_statuses)
        f_count = (
            sum(int(r["count"]) for r in rows if r is not None and r["count"] is not None)
            if f_status in {"confirmed", "partial_window"}
            else None
        )
        funnel_totals[fev] = {
            "count": f_count,
            "status": f_status,
            "source_ids": [r["source_id"] for r in rows if r is not None and r.get("source_id")],
        }

    # Pool qualifying outcomes for success_event
    succ_rows = [
        next((o for o in outcomes_by_del[did] if o["event"] == success_event), None)
        for did in del_ids
    ]
    succ_statuses = [r["status"] if r is not None else "unavailable" for r in succ_rows]
    outcome_status = _pool_status(succ_statuses)
    outcome_source_ids = [
        r["source_id"] for r in succ_rows if r is not None and r.get("source_id")
    ]
    measurement_defs = sorted(
        {
            r["measurement_definition"]
            for r in succ_rows
            if r is not None and r.get("measurement_definition")
        }
    )

    if outcome_status in {"confirmed", "partial_window"}:
        qualifying_outcomes: int | None = sum(
            int(r["count"]) for r in succ_rows if r is not None and r["count"] is not None
        )
    else:
        qualifying_outcomes = None

    # Compute primary metric from pooled spend & pooled qualifying outcomes
    observed_cpo: float | None = None
    if qualifying_outcomes is not None and qualifying_outcomes > 0:
        observed_cpo = round(spend_usd / qualifying_outcomes, 2)

    if objective == "cost_per_outcome":
        unit = "USD"
        if outcome_status in {"confirmed", "partial_window"}:
            if qualifying_outcomes is None or qualifying_outcomes == 0:
                p_status = "unavailable"
                p_value: float | int | None = None
            else:
                p_status = outcome_status
                p_value = round(spend_usd / qualifying_outcomes, 2)
        else:
            p_status = outcome_status
            p_value = None
    elif objective == "max_confirmed_outcomes":
        unit = "count"
        p_status = outcome_status
        p_value = qualifying_outcomes
    elif objective == "net_value":
        unit = "USD"
        if outcome_status in {"confirmed", "partial_window"} and qualifying_outcomes is not None:
            if ad_unit_value_override is not None:
                unit_contrib = float(ad_unit_value_override)
                p_status = outcome_status
                p_value = round(qualifying_outcomes * unit_contrib - spend_usd, 2)
            elif request.get("outcome_value_usd") is not None:
                ov = float(request["outcome_value_usd"])
                ic = float(request["incentive_cost_usd"] or 0.0)
                p_status = outcome_status
                p_value = round(qualifying_outcomes * (ov - ic) - spend_usd, 2)
            else:
                # Net value unit terms are missing from CSV and must be supplied from question prose
                p_status = "unavailable"
                p_value = None
        else:
            p_status = outcome_status
            p_value = None
    else:
        raise ValueError(f"Unsupported objective: {objective}")

    # Pool secondary metric numerator and denominator
    sec_by_del = {r["delivery_id"]: r for r in secondary_rows if r["metric"] == sec_metric}
    s_rows = [sec_by_del.get(did) for did in del_ids]
    s_statuses = [r["status"] if r is not None else "unavailable" for r in s_rows]
    s_status = _pool_status(s_statuses)
    s_source_ids = [r["source_id"] for r in s_rows if r is not None and r.get("source_id")]
    win_vals = sorted(
        {int(r["window_days"]) for r in s_rows if r is not None and r.get("window_days") is not None}
    )
    window_days = win_vals[0] if len(win_vals) == 1 else (win_vals if win_vals else None)

    den_vals = [int(r["denominator"]) for r in s_rows if r is not None and r.get("denominator") is not None]
    pooled_den: int | None = sum(den_vals) if len(den_vals) == len(s_rows) and s_rows else None

    if s_status in {"confirmed", "partial_window"}:
        pooled_num: int | None = sum(
            int(r["numerator"]) for r in s_rows if r is not None and r["numerator"] is not None
        )
        if pooled_den is None or pooled_den == 0:
            s_status = "unavailable"
            s_val: float | None = None
            meets_limit: bool | None = None
        else:
            s_val = round(100.0 * pooled_num / pooled_den, 2)
            meets_limit = _check_limit(s_val, sec_op, sec_limit)
    else:
        pooled_num = None
        s_val = None
        meets_limit = None

    # Headroom calculation
    ad_cap_usd = ad_limit["max_spend_usd"] if ad_limit is not None else None
    rem_cap = ad_limit["remaining_capacity"] if ad_limit is not None else None
    headroom = allocation_headroom(
        scope_cap_usd=scope["max_spend_usd"],
        ad_cap_usd=ad_cap_usd,
        remaining_capacity=rem_cap,
        observed_cost_per_outcome=observed_cpo,
        remaining_budget_usd=budget_usd,
        eligible=scope["eligible"],
    )

    bookable = (
        bool(scope["eligible"])
        and p_status == "confirmed"
        and s_status == "confirmed"
        and meets_limit is True
        and headroom["max_sensible_spend_usd"] > 0
        and (objective != "net_value" or (p_value is not None and p_value > 0))
    )

    return {
        "case_id": request["case_id"],
        "as_of": as_of,
        "ad_variant_id": ad_id,
        "scope": {"scope_id": scope["scope_id"]},
        "scope_eligible": bool(scope["eligible"]),
        "delivery_ids": del_ids,
        "spend_usd": spend_usd,
        "impressions": impressions,
        "clicks": clicks,
        "interactions": interactions,
        "video_starts": video_starts,
        "funnel_stages": funnel_totals,
        "qualifying_outcomes": qualifying_outcomes,
        "measurement_definitions": measurement_defs,
        "primary": {
            "name": objective,
            "value": p_value,
            "unit": unit,
            "status": p_status,
        },
        "secondary": {
            "name": sec_metric,
            "value": s_val,
            "unit": "percent",
            "numerator": pooled_num,
            "denominator": pooled_den,
            "window_days": window_days,
            "status": s_status,
            "operator": sec_op,
            "limit": sec_limit,
            "meets_limit": meets_limit,
        },
        "observed_cost_per_outcome_usd": observed_cpo,
        "headroom": headroom,
        "bookable": bookable,
        "source_ids": sorted(
            set(
                del_ids
                + [scope["scope_id"]]
                + outcome_source_ids
                + s_source_ids
                + ([ad_limit["source_id"]] if ad_limit is not None else [])
            )
        ),
    }


def compute_case_metrics(
    case_id: str,
    ctx: ToolContext | None = None,
    ad_unit_value_overrides: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Retrieve cutoff-enforced tool outputs for case_id and compute all (ad, scope) metrics."""
    c = ctx or ToolContext(ledger=EvidenceLedger(case_id=case_id))
    req = get_request(case_id, ctx=c)
    as_of = req["as_of"]
    scopes_res = list_scopes(case_id, ctx=c)
    deliveries_res = get_deliveries(case_id, as_of, ctx=c)
    deliveries = deliveries_res["deliveries"]
    delivery_ids = [d["delivery_id"] for d in deliveries]

    outcomes_res = get_outcomes(delivery_ids, as_of, event=None, ctx=c)
    secondary_res = get_secondary(delivery_ids, as_of, metric=req["secondary_metric"], ctx=c)
    limits_res = get_limits(case_id, as_of, ctx=c)

    scope_map = {s["scope_id"]: s for s in scopes_res["scopes"]}
    limit_map = {(l["scope_id"], l["ad_id"]): l for l in limits_res["ad_limits"]}

    grouped_dels: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for d in deliveries:
        grouped_dels[(d["ad_id"], d["scope_id"])].append(d)

    outcomes_by_del: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for o in outcomes_res["outcomes"]:
        outcomes_by_del[o["delivery_id"]].append(o)

    sec_by_del: dict[str, dict[str, Any]] = {}
    for s in secondary_res["secondary_reports"]:
        if s["metric"] == req["secondary_metric"]:
            sec_by_del[s["delivery_id"]] = s

    candidates: list[dict[str, Any]] = []
    overrides = ad_unit_value_overrides or {}
    for (aid, sid), del_list in sorted(grouped_dels.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        d_ids = [d["delivery_id"] for d in del_list]
        rel_outcomes = [o for did in d_ids for o in outcomes_by_del[did]]
        rel_sec = [sec_by_del[did] for did in d_ids if did in sec_by_del]
        cand = compute_candidate_metrics(
            request=req,
            scope=scope_map[sid],
            ad_id=aid,
            deliveries=del_list,
            outcomes_all=rel_outcomes,
            secondary_rows=rel_sec,
            ad_limit=limit_map.get((sid, aid)),
            ad_unit_value_override=overrides.get(aid),
        )
        candidates.append(cand)

    return {
        "case_id": case_id,
        "as_of": as_of,
        "request": req,
        "candidates": candidates,
    }


def compare_against_samples(dataset_dir: Path = DATASET_DIR) -> dict[str, Any]:
    """Run compute_case_metrics across all 37 samples and compare to sample_output.csv."""
    sample_out_path = dataset_dir / "sample_output.csv"
    with sample_out_path.open("r", encoding="utf-8", newline="") as f:
        sample_rows = list(csv.DictReader(f))

    ctx = ToolContext(dataset_dir=dataset_dir, ledger=EvidenceLedger())
    rows_table: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []
    total_pairs = 0
    matched_pairs = 0

    try:
        for row in sample_rows:
            cid = row["case_id"]
            expected_dms = json.loads(row["decision_metrics_json"])
            computed = compute_case_metrics(cid, ctx=ctx)
            comp_map = {
                (c["ad_variant_id"], c["scope"]["scope_id"]): c
                for c in computed["candidates"]
            }

            for dm in expected_dms:
                total_pairs += 1
                aid = dm["ad_variant_id"]
                sid = dm["scope"]["scope_id"]
                ep = dm["primary"]
                es = dm["secondary"]
                cand = comp_map.get((aid, sid))

                if cand is None:
                    cause = "Missing (ad_id, scope_id) pair in computed candidates"
                    mismatches.append({"case_id": cid, "ad_id": aid, "scope_id": sid, "cause": cause})
                    rows_table.append(
                        {
                            "case_id": cid,
                            "ad_id": aid,
                            "scope_id": sid,
                            "exp_p": f"{ep['value']} ({ep['status']})",
                            "got_p": "MISSING",
                            "exp_s": f"{es['value']} ({es['status']})",
                            "got_s": "MISSING",
                            "match": False,
                        }
                    )
                    continue

                cp = cand["primary"]
                cs = cand["secondary"]
                reasons: list[str] = []

                if cp["status"] != ep["status"]:
                    reasons.append(f"primary status {cp['status']} != {ep['status']}")
                if (cp["value"] is None) != (ep["value"] is None):
                    reasons.append(f"primary value {cp['value']} != {ep['value']}")
                elif cp["value"] is not None and abs(float(cp["value"]) - float(ep["value"])) > 0.015:
                    reasons.append(f"primary value {cp['value']} != {ep['value']}")

                if cs["status"] != es["status"]:
                    reasons.append(f"secondary status {cs['status']} != {es['status']}")
                if (cs["value"] is None) != (es["value"] is None):
                    reasons.append(f"secondary value {cs['value']} != {es['value']}")
                elif cs["value"] is not None and abs(float(cs["value"]) - float(es["value"])) > 0.015:
                    reasons.append(f"secondary value {cs['value']} != {es['value']}")
                if cs["meets_limit"] != es.get("meets_limit"):
                    reasons.append(f"meets_limit {cs['meets_limit']} != {es.get('meets_limit')}")

                is_match = len(reasons) == 0
                if is_match:
                    matched_pairs += 1
                else:
                    mismatches.append(
                        {"case_id": cid, "ad_id": aid, "scope_id": sid, "cause": "; ".join(reasons)}
                    )

                rows_table.append(
                    {
                        "case_id": cid,
                        "ad_id": aid,
                        "scope_id": sid,
                        "exp_p": f"{ep['value']} ({ep['status']})",
                        "got_p": f"{cp['value']} ({cp['status']})",
                        "exp_s": f"{es['value']} ({es['status']})",
                        "got_s": f"{cs['value']} ({cs['status']})",
                        "match": is_match,
                    }
                )
    finally:
        ctx.close()

    return {
        "total_cases": len(sample_rows),
        "total_pairs": total_pairs,
        "matched_pairs": matched_pairs,
        "match_rate_pct": round(100.0 * matched_pairs / total_pairs, 2) if total_pairs else 0.0,
        "mismatches": mismatches,
        "rows": rows_table,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute metrics or verify against 37 sample_output.csv cases.")
    parser.add_argument("--check-samples", action="store_true", help="Compare computed metrics against all 37 samples.")
    parser.add_argument("--case-id", help="Compute metrics JSON for a single case_id.")
    args = parser.parse_args(argv)

    if args.check_samples:
        report = compare_against_samples()
        print(f"{'CASE':<9} {'AD':<8} {'SCOPE':<10} {'EXP_PRIMARY':<22} {'GOT_PRIMARY':<22} {'EXP_SEC':<22} {'GOT_SEC':<22} MATCH")
        print("-" * 126)
        for r in report["rows"]:
            print(
                f"{r['case_id']:<9} {r['ad_id']:<8} {r['scope_id']:<10} "
                f"{r['exp_p']:<22} {r['got_p']:<22} {r['exp_s']:<22} {r['got_s']:<22} {r['match']}"
            )
        print("-" * 126)
        print(
            f"Summary: {report['matched_pairs']}/{report['total_pairs']} pairs matched across "
            f"{report['total_cases']} cases ({report['match_rate_pct']}%). Mismatches: {len(report['mismatches'])}"
        )
        for m in report["mismatches"]:
            print("  MISMATCH:", m)
        return 0 if not report["mismatches"] else 1

    if args.case_id:
        res = compute_case_metrics(args.case_id)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
