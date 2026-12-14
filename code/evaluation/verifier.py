"""Three-layer (Evidence, Reasoning, Decision) per-case evaluator."""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Callable

CODE_ROOT = Path(__file__).resolve().parents[1]
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from creative import describe as creative_describe  # noqa: E402
from creative import verify_creative_reference  # noqa: E402
from evaluation.judge import call_judge_json  # noqa: E402
from metrics import compute_case_metrics  # noqa: E402
from tools import EvidenceLedger, ToolContext, get_ab_tests, get_request, list_ads, list_scopes  # noqa: E402


def _close(a: float | int | None, b: float | int | None, tol: float = 0.02) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= tol


def _parse_trace(trace_path: Path | None) -> dict[str, Any]:
    if not trace_path or not trace_path.exists():
        return {
            "exists": False,
            "tools_called": [],
            "tool_steps": {},
            "source_ids": set(),
            "degraded": False,
            "corrections": [],
            "ad_unit_value_overrides": {},
        }

    tools_called: list[str] = []
    tool_steps: dict[str, list[int]] = defaultdict(list)
    source_ids: set[str] = set()
    degraded = False
    corrections: list[dict[str, Any]] = []
    overrides: dict[str, float] = {}

    for step_idx, line in enumerate(trace_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        ev = json.loads(line)
        etype = ev.get("event")
        if etype == "tool_result":
            tname = ev.get("tool", "")
            tools_called.append(tname)
            tool_steps[tname].append(step_idx)
            if tname == "compute_metrics" and ev.get("args"):
                try:
                    args_d = json.loads(ev["args"]) if isinstance(ev["args"], str) else ev["args"]
                    if isinstance(args_d.get("ad_unit_value_overrides"), dict):
                        for k, v in args_d["ad_unit_value_overrides"].items():
                            overrides[str(k)] = float(v)
                except Exception:
                    pass
        if isinstance(ev.get("source_ids"), list):
            source_ids.update(str(x) for x in ev["source_ids"])
        if etype == "post_check_corrections":
            corrections.extend(ev.get("corrections", []))
        if etype == "complete":
            degraded = bool(ev.get("degraded", False))

    return {
        "exists": True,
        "tools_called": tools_called,
        "tool_steps": dict(tool_steps),
        "source_ids": source_ids,
        "degraded": degraded,
        "corrections": corrections,
        "ad_unit_value_overrides": overrides,
    }


def _check_source_in_db_and_cutoff(
    source_id: str,
    as_of: str,
    ctx: ToolContext,
) -> tuple[bool, str | None]:
    """Verify source_id exists in DB/requests and was not created/effective after as_of."""
    if source_id.startswith("case_"):
        return (source_id in ctx.load_requests()), None
    if source_id.startswith("campaign_"):
        r = ctx.conn("ads").execute("SELECT 1 FROM ads WHERE campaign_id = ? LIMIT 1", (source_id,)).fetchone()
        return (r is not None), None
    if source_id.startswith("scope_"):
        r = ctx.conn("case_scopes").execute("SELECT 1 FROM case_scopes WHERE scope_id = ?", (source_id,)).fetchone()
        return (r is not None), None
    if source_id.startswith("ad_"):
        r = ctx.conn("ads").execute("SELECT 1 FROM ads WHERE ad_id = ?", (source_id,)).fetchone()
        return (r is not None), None
    if source_id.startswith("delivery_"):
        r = ctx.conn("delivery_report").execute(
            "SELECT delivery_date FROM delivery_report WHERE delivery_id = ?", (source_id,)
        ).fetchone()
        if not r:
            return False, None
        return True, (f"{source_id} delivery_date={r[0]} > {as_of}" if r[0] > as_of else None)
    if source_id.startswith("outcome-report_"):
        r = ctx.conn("outcome_reports").execute(
            "SELECT reported_on FROM outcome_reports WHERE report_id = ?", (source_id,)
        ).fetchone()
        if not r:
            return False, None
        return True, (f"{source_id} reported_on={r[0]} > {as_of}" if r[0] > as_of else None)
    if source_id.startswith("secondary-report_"):
        r = ctx.conn("secondary_reports").execute(
            "SELECT reported_on FROM secondary_reports WHERE report_id = ?", (source_id,)
        ).fetchone()
        if not r:
            return False, None
        return True, (f"{source_id} reported_on={r[0]} > {as_of}" if r[0] > as_of else None)
    if source_id.startswith("ad-limit_"):
        r = ctx.conn("ad_limits").execute(
            "SELECT effective_on, reported_on FROM ad_limits WHERE limit_id = ?", (source_id,)
        ).fetchone()
        if not r:
            return False, None
        if r[0] > as_of or r[1] > as_of:
            return True, f"{source_id} effective_on={r[0]}/reported_on={r[1]} > {as_of}"
        return True, None
    if source_id.startswith("ab-test_"):
        r = ctx.conn("ab_tests").execute(
            "SELECT MAX(reported_on) FROM ab_tests WHERE comparison_id = ?", (source_id,)
        ).fetchone()
        if not r or r[0] is None:
            return False, None
        return True, (f"{source_id} reported_on={r[0]} > {as_of}" if r[0] > as_of else None)
    if source_id.startswith("video-segment_"):
        r = ctx.conn("video_segment_metrics").execute(
            "SELECT reported_on FROM video_segment_metrics WHERE segment_report_id = ?", (source_id,)
        ).fetchone()
        if not r:
            return False, None
        return True, (f"{source_id} reported_on={r[0]} > {as_of}" if r[0] > as_of else None)
    return False, None


def _extract_question_net_value_overrides(question: str) -> dict[str, float]:
    """Parse explicit per-ad dollar terms from net_value prose questions when CSV column is blank."""
    out: dict[str, float] = {}
    for m in re.finditer(r"\$(\d+(?:\.\d+)?)\s+(?:per\s+[^\.]+?\s+)?for\s+(ad_\d+)", question, flags=re.IGNORECASE):
        out[m.group(2)] = float(m.group(1))
    for m in re.finditer(r"(ad_\d+)\s+is\s+\$(\d+(?:\.\d+)?)", question, flags=re.IGNORECASE):
        out[m.group(1)] = float(m.group(2))
    return out


def evaluate_case(
    row: dict[str, str],
    ctx: ToolContext,
    trace_path: Path | None = None,
    judge_caller: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    require_trace: bool = False,
) -> dict[str, Any]:
    """Run all three evaluation layers (Evidence, Reasoning, Decision) on a single plan row."""
    cid = row["case_id"]
    req = get_request(cid, ctx=ctx)
    as_of = req["as_of"]
    budget_usd = float(req["budget_usd"])
    objective = req["objective"]

    failing_checks: list[str] = []
    notes: list[str] = []

    allocs = json.loads(row["allocations_json"])
    dms = json.loads(row["decision_metrics_json"])
    cres = json.loads(row["creative_recommendations_json"])
    comps = json.loads(row["comparisons_json"])
    refs = json.loads(row["evidence_refs_json"])
    rationale = row.get("rationale", "")
    unalloc_raw = float(row["unallocated_budget_usd"])

    # ---------------- LAYER 1: EVIDENCE ----------------
    trace = _parse_trace(trace_path)
    if trace["exists"]:
        called = set(trace["tools_called"])
        # Check retrieval coverage (either individual tools or compute_metrics)
        has_brief = "get_brief" in called
        has_scopes = "list_scopes" in called or "compute_metrics" in called
        has_perf = ({"get_deliveries", "get_outcomes", "get_secondary"}.issubset(called)) or ("compute_metrics" in called)
        has_limits = "get_limits" in called or "compute_metrics" in called
        if not has_brief:
            notes.append("evidence.trace_missing_get_brief")
        if not has_scopes:
            failing_checks.append("evidence.trace_missing_scopes")
        if not has_perf:
            failing_checks.append("evidence.trace_missing_performance")
        if not has_limits:
            failing_checks.append("evidence.trace_missing_limits")

        ab_vis = get_ab_tests(cid, as_of, ctx=ctx)["comparisons"]
        if ab_vis and "get_ab_tests" not in called:
            failing_checks.append("evidence.trace_missing_ab_tests")
    elif require_trace:
        failing_checks.append("evidence.missing_trace_file")
    else:
        notes.append("evidence.no_trace_file_standalone_csv")

    for ref in refs:
        sid = ref.get("source_id", "")
        exists_db, cutoff_err = _check_source_in_db_and_cutoff(sid, as_of, ctx)
        if not exists_db:
            failing_checks.append(f"evidence.unknown_source_id:{sid}")
        if cutoff_err:
            failing_checks.append(f"evidence.post_cutoff:{cutoff_err}")
        if trace["exists"] and trace["source_ids"] and sid not in trace["source_ids"]:
            failing_checks.append(f"evidence.not_in_trace_ledger:{sid}")

    # ---------------- LAYER 2: REASONING ----------------
    overrides = dict(trace["ad_unit_value_overrides"])
    if objective == "net_value" and req["outcome_value_usd"] is None and not overrides:
        overrides = _extract_question_net_value_overrides(req["question"])

    cm = compute_case_metrics(cid, ctx=ctx, ad_unit_value_overrides=overrides or None)
    cand_map = {(c["ad_variant_id"], c["scope"]["scope_id"]): c for c in cm["candidates"]}

    # Independent metric recomputation comparison
    for dm in dms:
        aid = dm["ad_variant_id"]
        sid = dm["scope"]["scope_id"]
        cand = cand_map.get((aid, sid))
        if cand is None:
            failing_checks.append(f"reasoning.unknown_candidate:{aid}@{sid}")
            continue
        p = dm["primary"]
        s = dm["secondary"]
        cp, cs = cand["primary"], cand["secondary"]
        if p["status"] != cp["status"] or not _close(p.get("value"), cp["value"]):
            failing_checks.append(
                f"reasoning.metric_mismatch:{aid}@{sid}.primary({p.get('value')}/{p['status']}!={cp['value']}/{cp['status']})"
            )
        if (
            s["status"] != cs["status"]
            or not _close(s.get("value"), cs["value"])
            or s.get("meets_limit") != cs["meets_limit"]
        ):
            failing_checks.append(
                f"reasoning.metric_mismatch:{aid}@{sid}.secondary({s.get('value')}/{s['status']}!={cs['value']}/{cs['status']})"
            )
        if dm.get("spend_usd") is not None and not _close(dm["spend_usd"], cand["spend_usd"]):
            failing_checks.append(f"reasoning.metric_mismatch:{aid}@{sid}.spend_usd")
        if dm.get("qualifying_outcomes") is not None and dm["qualifying_outcomes"] != cand["qualifying_outcomes"]:
            failing_checks.append(f"reasoning.metric_mismatch:{aid}@{sid}.qualifying_outcomes")

    # Comparisons reasoning checks
    ab_db = {c["comparison_id"]: c for c in get_ab_tests(cid, as_of, ctx=ctx)["comparisons"]}
    for comp in comps:
        if comp.get("status") == "analyzed":
            comp_id = comp.get("comparison_id")
            if not comp_id or comp_id not in ab_db:
                failing_checks.append(f"reasoning.invalid_analyzed_comparison:{comp_id}")
                continue
            db_comp = ab_db[comp_id]
            db_arms = {a["arm_id"] for a in db_comp["arms"]}
            if set(comp.get("arms", [])) != db_arms:
                failing_checks.append(f"reasoning.comparison_arms_mismatch:{comp_id}")
            # Multi-element check: if varied > 1 element, finding shouldn't claim single-element causation unqualified
            if len(comp.get("varied", [])) > 1:
                finding_low = (comp.get("finding") or "").lower()
                if "only" not in finding_low and "both" not in finding_low and "full" not in finding_low and "as tested" not in finding_low:
                    notes.append(f"reasoning.multi_element_caveat_weak:{comp_id}")
        elif comp.get("status") == "proposed":
            if comp.get("comparison_id") is not None:
                failing_checks.append("reasoning.proposed_comparison_non_null_id")
            drule = (comp.get("decision_rule") or "").lower()
            if not drule:
                failing_checks.append("reasoning.proposed_missing_decision_rule")
            else:
                has_sec_mention = any(
                    k in drule
                    for k in [
                        req["secondary_metric"].replace("_", " "),
                        req["secondary_metric"],
                        f"{int(req['secondary_limit_pct'])}%" if req["secondary_limit_pct"].is_integer() else str(req["secondary_limit_pct"]),
                        "%",
                        "uninstall",
                        "return",
                        "cancellation",
                        "failure",
                        "late",
                        "rejection",
                        "no-show",
                        "completion",
                    ]
                )
                has_pri_mention = any(
                    k in drule
                    for k in ["cost", "lower", "cheaper", "outcome", "net", "value", "order", "pickup", "workflow", "install", "review", "estimate"]
                )
                if not (has_sec_mention and has_pri_mention):
                    failing_checks.append("reasoning.decision_rule_incomplete")
            if "estimated_cost_usd" in comp and "available_for_test_usd" in comp:
                est = float(comp["estimated_cost_usd"])
                avail = float(comp["available_for_test_usd"])
                if not _close(avail, unalloc_raw, tol=0.02):
                    failing_checks.append(f"reasoning.test_available_mismatch:{avail}!={unalloc_raw}")
                if comp.get("fits_budget") is not (est <= avail + 1e-6):
                    failing_checks.append("reasoning.test_fits_budget_mismatch")

    # Creative claims check (deterministic reference guard + LLM-judge)
    for cr in cres:
        aid = cr.get("ad_variant_id")
        ref_str = cr.get("reference")
        desc = creative_describe(aid, as_of=as_of, ctx=ctx) if aid else None
        if aid and ref_str:
            g = verify_creative_reference(aid, ref_str, as_of=as_of, ctx=ctx)
            if not g["valid"]:
                failing_checks.append(f"reasoning.creative_unsupported:{aid}:{g.get('reason','')}")
        elif aid and not ref_str:
            notes.append(f"reasoning.creative_missing_reference:{aid}")

        j_res = call_judge_json(
            cid,
            "creative_claim",
            {"recommendation": cr, "creative_description": desc},
            judge_caller=judge_caller,
        )
        if j_res.get("available"):
            if j_res.get("supported") is False:
                failing_checks.append(f"reasoning.judge_creative_unsupported:{j_res.get('issue','')}")
        else:
            notes.append("reasoning.judge_unavailable")

    # ---------------- LAYER 3: DECISION ----------------
    scopes_list = list_scopes(cid, ctx=ctx)["scopes"]
    scope_map = {s["scope_id"]: s for s in scopes_list}
    camp_ads = {a["ad_id"] for a in list_ads(cid, source="campaign", ctx=ctx)["ads"]}

    alloc_sum = 0.0
    scope_totals: dict[str, float] = defaultdict(float)
    funded_pairs: set[tuple[str, str]] = set()
    for a in allocs:
        aid = a["ad_variant_id"]
        sid = a["scope"]["scope_id"]
        amt = float(a["allocation_usd"])
        funded_pairs.add((aid, sid))
        alloc_sum += amt
        scope_totals[sid] += amt

        if amt < 0:
            failing_checks.append(f"decision.negative_allocation:{aid}@{sid}")
        if aid not in camp_ads:
            failing_checks.append(f"decision.invalid_ad:{aid}")
        sc = scope_map.get(sid)
        if not sc:
            failing_checks.append(f"decision.invalid_scope:{sid}")
        elif not sc["eligible"]:
            failing_checks.append(f"decision.ineligible_scope:{sid}")

        cand = cand_map.get((aid, sid))
        if cand is None:
            failing_checks.append(f"decision.no_visible_evidence:{aid}@{sid}")
        else:
            if cand["primary"]["status"] != "confirmed" or cand["secondary"]["status"] != "confirmed":
                failing_checks.append(f"decision.funded_unconfirmed:{aid}@{sid}")
            if cand["secondary"]["meets_limit"] is not True:
                failing_checks.append(f"decision.secondary_limit_failed:{aid}@{sid}")
            if objective == "net_value" and (cand["primary"]["value"] is None or float(cand["primary"]["value"]) <= 0):
                failing_checks.append(f"decision.nonpositive_net_value:{aid}@{sid}")
            cap = cand["headroom"]["max_sensible_spend_usd"]
            if amt > cap + 1e-6:
                failing_checks.append(f"decision.exceeds_headroom:{aid}@{sid}({amt}>{cap})")

    for sid, stot in scope_totals.items():
        sc = scope_map.get(sid)
        if sc and sc["max_spend_usd"] is not None and stot > float(sc["max_spend_usd"]) + 1e-6:
            failing_checks.append(f"decision.exceeds_scope_cap:{sid}({stot}>{sc['max_spend_usd']})")

    if alloc_sum > budget_usd + 1e-6:
        failing_checks.append(f"decision.over_budget:{alloc_sum}>{budget_usd}")
    if abs(unalloc_raw - (budget_usd - alloc_sum)) > 1e-6:
        failing_checks.append(f"decision.unallocated_mismatch:{unalloc_raw}!={budget_usd - alloc_sum}")

    # Objective ordering sanity: did we leave budget unused while a strictly bookable candidate had positive unused headroom,
    # or fund a strictly worse bookable candidate when a better one still had unused scope+ad headroom?
    # Note: check unused budget against remaining headroom of non-full bookable candidates
    bookable_cands = [c for c in cm["candidates"] if c["bookable"]]
    # Simple greedy check for unused money left on the table
    rem_budget = round(budget_usd - alloc_sum, 2)
    if rem_budget > 1e-6 and bookable_cands:
        # Check if any bookable candidate had unused headroom under scope & ad cap
        for bc in bookable_cands:
            bsid = bc["scope"]["scope_id"]
            baid = bc["ad_variant_id"]
            already_pair = sum(float(a["allocation_usd"]) for a in allocs if a["ad_variant_id"] == baid and a["scope"]["scope_id"] == bsid)
            scope_rem = (
                float(scope_map[bsid]["max_spend_usd"]) - scope_totals[bsid]
                if scope_map[bsid]["max_spend_usd"] is not None
                else rem_budget
            )
            pair_rem = bc["headroom"]["max_sensible_spend_usd"] - already_pair
            if min(rem_budget, scope_rem, pair_rem) > 0.5:
                notes.append(f"decision.unused_bookable_headroom:{baid}@{bsid}")
                break

    if trace["degraded"]:
        notes.append("agent.degraded_fallback")
    if trace["corrections"]:
        notes.append(f"agent.metric_corrections:{len(trace['corrections'])}")

    if failing_checks:
        verdict = "FAIL"
        reason = failing_checks[0]
    elif notes:
        verdict = "PASS_WITH_NOTES"
        reason = "; ".join(notes[:3])
    else:
        verdict = "PASS"
        reason = "All Evidence, Reasoning, and Decision checks passed."

    return {
        "case_id": cid,
        "verdict": verdict,
        "reason": reason,
        "failing_checks": failing_checks,
        "notes": notes,
        "trace_steps": trace["tool_steps"],
        "degraded": trace["degraded"],
        "metric_corrections": trace["corrections"],
    }
