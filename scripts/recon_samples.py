"""Reconnaissance script 2: reproduce sample_output.csv numbers via SQL/Python formulas across all 37 sample cases."""
import csv
import json
import sqlite3
from collections import defaultdict
from pathlib import Path

DATASET = Path("dataset")


def load_tables():
    cs = sqlite3.connect(DATASET / "case_scopes.sqlite")
    dr = sqlite3.connect(DATASET / "delivery_report.sqlite")
    ads = sqlite3.connect(DATASET / "ads.sqlite")
    out = sqlite3.connect(DATASET / "outcome_reports.sqlite")
    sec = sqlite3.connect(DATASET / "secondary_reports.sqlite")
    al = sqlite3.connect(DATASET / "ad_limits.sqlite")
    ab = sqlite3.connect(DATASET / "ab_tests.sqlite")
    vsm = sqlite3.connect(DATASET / "video_segment_metrics.sqlite")
    return cs, dr, ads, out, sec, al, ab, vsm


def latest_outcome_by_cutoff(out_con, delivery_id: str, event: str, as_of: str):
    rows = out_con.execute(
        """
        SELECT report_id, count, reported_on, settles_on, measurement_definition
        FROM outcome_reports
        WHERE delivery_id = ? AND event = ? AND reported_on <= ?
        ORDER BY reported_on DESC, report_id DESC
        """,
        (delivery_id, event, as_of),
    ).fetchall()
    return rows[0] if rows else None


def latest_secondary_by_cutoff(sec_con, delivery_id: str, metric: str, as_of: str):
    rows = sec_con.execute(
        """
        SELECT report_id, numerator, denominator, window_days, reported_on, settles_on
        FROM secondary_reports
        WHERE delivery_id = ? AND metric = ? AND reported_on <= ?
        ORDER BY reported_on DESC, report_id DESC
        """,
        (delivery_id, metric, as_of),
    ).fetchall()
    return rows[0] if rows else None


def effective_ad_limit_by_cutoff(al_con, scope_id: str, ad_id: str, as_of: str):
    rows = al_con.execute(
        """
        SELECT limit_id, max_spend_usd, remaining_capacity, effective_on, reported_on, reason
        FROM ad_limits
        WHERE scope_id = ? AND ad_id = ? AND reported_on <= ? AND effective_on <= ?
        ORDER BY effective_on DESC, reported_on DESC, limit_id DESC
        """,
        (scope_id, ad_id, as_of, as_of),
    ).fetchall()
    return rows[0] if rows else None


def inspect_5_varied_cases(conns):
    cs, dr, ads, out, sec, al, ab, vsm = conns
    with open(DATASET / "sample_marketing_requests.csv", encoding="utf-8") as f:
        reqs = {r["case_id"]: r for r in csv.DictReader(f)}
    with open(DATASET / "sample_output.csv", encoding="utf-8") as f:
        outs = {r["case_id"]: r for r in csv.DictReader(f)}

    chosen = ["case_01", "case_03", "case_12", "case_636", "case_33"]
    print("=" * 80)
    print("DEEP DIVE INTO 5 VARIED SAMPLE CASES")
    print("=" * 80)
    for cid in chosen:
        req = reqs[cid]
        ans = outs[cid]
        as_of = req["as_of"]
        print(f"\n>>> {cid} | obj={req['objective']} | budget={req['budget_usd']} | as_of={as_of} | deadline={req['decision_deadline']}")
        print(f"    success_event={req['success_event']} | val={req['outcome_value_usd']} | inc={req['incentive_cost_usd']}")
        print(f"    secondary={req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}%")
        print(f"    question={req['question']}")

        scopes = cs.execute(
            "SELECT scope_id, country, region, audience, channel, language, eligible, max_spend_usd FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
            (cid,),
        ).fetchall()
        for sc in scopes:
            sid, cty, reg, aud, ch, lang, elig, sc_cap = sc
            print(f"  Scope {sid}: {cty}/{reg} | {aud} | ch={ch} | lang={lang} | elig={elig} | scope_cap={sc_cap}")
            dels = dr.execute(
                "SELECT delivery_id, ad_id, delivery_date, impressions, clicks, spend_usd FROM delivery_report WHERE scope_id = ? AND delivery_date <= ? ORDER BY ad_id, delivery_date",
                (sid, as_of),
            ).fetchall()
            for did, aid, ddate, imp, clk, spend in dels:
                o = latest_outcome_by_cutoff(out, did, req["success_event"], as_of)
                s = latest_secondary_by_cutoff(sec, did, req["secondary_metric"], as_of)
                lim = effective_ad_limit_by_cutoff(al, sid, aid, as_of)
                ad_row = ads.execute("SELECT ad_source, brand, media_path FROM ads WHERE ad_id = ?", (aid,)).fetchone()
                print(f"    Del {did} | ad={aid} ({ad_row[0]}) | date={ddate} | spend={spend} | out={o} | sec={s} | ad_lim={lim}")

        print("  SAMPLE OUTPUT:")
        print("    allocations:", ans["allocations_json"])
        print("    unallocated:", ans["unallocated_budget_usd"])
        print("    decision_metrics:", ans["decision_metrics_json"])
        if ans["comparisons_json"] != "[]":
            print("    comparisons:", ans["comparisons_json"])
        if ans["creative_recommendations_json"] != "[]":
            print("    creative_recs:", ans["creative_recommendations_json"])


def check_all_37_samples(conns):
    cs, dr, ads, out, sec, al, ab, vsm = conns
    with open(DATASET / "sample_marketing_requests.csv", encoding="utf-8") as f:
        reqs = list(csv.DictReader(f))
    with open(DATASET / "sample_output.csv", encoding="utf-8") as f:
        outs = {r["case_id"]: r for r in csv.DictReader(f)}

    print("\n" + "=" * 80)
    print("FORMULA VERIFICATION ACROSS ALL 37 SAMPLE CASES")
    print("=" * 80)

    dm_mismatches = []
    alloc_mismatches = []

    for req in reqs:
        cid = req["case_id"]
        as_of = req["as_of"]
        obj = req["objective"]
        event = req["success_event"]
        sec_metric = req["secondary_metric"]
        sec_op = req["secondary_operator"]
        sec_lim = float(req["secondary_limit_pct"])
        budget = float(req["budget_usd"])
        val_usd = float(req["outcome_value_usd"]) if req["outcome_value_usd"] else 0.0
        inc_usd = float(req["incentive_cost_usd"]) if req["incentive_cost_usd"] else 0.0

        ans = outs[cid]
        ans_dms = json.loads(ans["decision_metrics_json"])
        ans_allocs = json.loads(ans["allocations_json"])
        ans_unalloc = float(ans["unallocated_budget_usd"])

        # Pool deliveries by (ad_id, scope_id)
        scopes = cs.execute(
            "SELECT scope_id, eligible, max_spend_usd FROM case_scopes WHERE case_id = ?",
            (cid,),
        ).fetchall()
        scope_info = {s[0]: (s[1], s[2]) for s in scopes}

        grouped = defaultdict(list)
        for sid in scope_info:
            for did, aid, ddate, spend in dr.execute(
                "SELECT delivery_id, ad_id, delivery_date, spend_usd FROM delivery_report WHERE scope_id = ? AND delivery_date <= ?",
                (sid, as_of),
            ).fetchall():
                grouped[(aid, sid)].append((did, ddate, spend))

        computed = {}
        for (aid, sid), del_list in grouped.items():
            total_spend = sum(d[2] for d in del_list)
            outcomes_list = [latest_outcome_by_cutoff(out, d[0], event, as_of) for d in del_list]
            sec_list = [latest_secondary_by_cutoff(sec, d[0], sec_metric, as_of) for d in del_list]

            # Check primary status & value
            if any(o is None for o in outcomes_list):
                p_status = "unavailable"
                q_out = None
            elif any(o[1] is None for o in outcomes_list):
                # settles_on > as_of -> pending; or <= as_of?
                p_status = "pending"
                q_out = None
            else:
                p_status = "confirmed"
                q_out = sum(o[1] for o in outcomes_list)

            if p_status == "confirmed":
                if obj == "cost_per_outcome":
                    p_val = round(total_spend / q_out, 2) if q_out > 0 else None
                    if q_out == 0:
                        p_status = "unavailable"
                elif obj == "max_confirmed_outcomes":
                    p_val = q_out
                elif obj == "net_value":
                    p_val = round(q_out * (val_usd - inc_usd) - total_spend, 2)
                else:
                    p_val = None
            else:
                p_val = None

            # Secondary metric pooling
            if any(s is None for s in sec_list):
                s_status = "unavailable"
                s_num = None
                s_den = None
                s_val = None
                meets = None
            elif any(s[1] is None for s in sec_list):
                s_status = "pending"
                s_num = None
                s_den = sum(s[2] for s in sec_list if s[2] is not None)
                s_val = None
                meets = None
            else:
                s_num = sum(s[1] for s in sec_list)
                s_den = sum(s[2] for s in sec_list)
                if s_den == 0:
                    s_status = "unavailable"
                    s_val = None
                    meets = None
                else:
                    s_status = "confirmed"
                    s_val = round(100.0 * s_num / s_den, 2)
                    if sec_op == "<=":
                        meets = s_val <= sec_lim + 1e-9
                    else:
                        meets = s_val >= sec_lim - 1e-9

            computed[(aid, sid)] = {
                "spend": total_spend,
                "q_out": q_out,
                "p_status": p_status,
                "p_val": p_val,
                "s_status": s_status,
                "s_val": s_val,
                "s_num": s_num,
                "s_den": s_den,
                "meets": meets,
                "n_dels": len(del_list),
            }

        # Compare computed against ans_dms
        for dm in ans_dms:
            key = (dm["ad_variant_id"], dm["scope"]["scope_id"])
            if key not in computed:
                dm_mismatches.append((cid, key, "MISSING_IN_COMPUTED", dm))
                continue
            c = computed[key]
            ap = dm["primary"]
            asec = dm["secondary"]
            diffs = []
            if ap["status"] != c["p_status"]:
                diffs.append(f"p_status: ans={ap['status']} comp={c['p_status']}")
            elif ap["value"] is not None and c["p_val"] is not None and abs(float(ap["value"]) - float(c["p_val"])) > 0.02:
                diffs.append(f"p_val: ans={ap['value']} comp={c['p_val']} (n_dels={c['n_dels']}, spend={c['spend']}, q={c['q_out']})")
            elif (ap["value"] is None) != (c["p_val"] is None):
                diffs.append(f"p_val_null: ans={ap['value']} comp={c['p_val']}")

            if asec["status"] != c["s_status"]:
                diffs.append(f"s_status: ans={asec['status']} comp={c['s_status']}")
            elif asec["value"] is not None and c["s_val"] is not None and abs(float(asec["value"]) - float(c["s_val"])) > 0.02:
                diffs.append(f"s_val: ans={asec['value']} comp={c['s_val']}")
            if asec.get("meets_limit") != c["meets"]:
                diffs.append(f"meets_limit: ans={asec.get('meets_limit')} comp={c['meets']}")

            if diffs:
                dm_mismatches.append((cid, key, diffs, dm))

        # Check greedy deterministic allocation with caps
        # Candidates: eligible scope, primary confirmed, secondary confirmed & meets_limit == True
        candidates = []
        for (aid, sid), c in computed.items():
            elig, sc_cap = scope_info[sid]
            if not elig:
                continue
            if c["p_status"] != "confirmed" or c["s_status"] != "confirmed" or not c["meets"]:
                continue
            if obj == "net_value" and (c["p_val"] is None or c["p_val"] <= 0):
                continue
            lim = effective_ad_limit_by_cutoff(al, sid, aid, as_of)
            ad_cap = lim[1] if (lim and lim[1] is not None) else None
            rem_cap = lim[2] if (lim and lim[2] is not None) else None
            # Check how remaining_capacity converts to spend!
            if obj == "cost_per_outcome":
                score = (c["p_val"], sid, aid)
            elif obj == "max_confirmed_outcomes":
                # Could be sorted by cost_per_outcome or outcomes per dollar? Let's check both!
                cpo = c["spend"] / c["q_out"] if c["q_out"] > 0 else 1e9
                score = (cpo, -c["q_out"], sid, aid)
            elif obj == "net_value":
                roi = c["p_val"] / c["spend"] if c["spend"] > 0 else 0
                score = (-roi, -c["p_val"], sid, aid)
            candidates.append((score, aid, sid, sc_cap, ad_cap, rem_cap, c))

        candidates.sort(key=lambda x: x[0])
        rem_budget = budget
        scope_used = defaultdict(float)
        pred_allocs = {}
        for score, aid, sid, sc_cap, ad_cap, rem_cap, c in candidates:
            if rem_budget <= 0:
                break
            cap = rem_budget
            if sc_cap is not None:
                cap = min(cap, sc_cap - scope_used[sid])
            if ad_cap is not None:
                cap = min(cap, ad_cap)
            # Note: check if remaining_capacity * cpo is ever tighter or not
            if cap > 0:
                pred_allocs[(aid, sid)] = round(cap, 2)
                scope_used[sid] += cap
                rem_budget = round(rem_budget - cap, 2)

        ans_map = {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in ans_allocs}
        if pred_allocs != ans_map or abs(rem_budget - ans_unalloc) > 0.01:
            alloc_mismatches.append((cid, obj, budget, pred_allocs, ans_map, rem_budget, ans_unalloc))

    print(f"Decision metrics mismatches across 37 samples: {len(dm_mismatches)}")
    for m in dm_mismatches[:20]:
        print("  DM MISMATCH:", m[:3])

    print(f"\nAllocation mismatches (simple greedy with scope_cap + ad_max_spend_usd) across 37 samples: {len(alloc_mismatches)}")
    for m in alloc_mismatches:
        print(f"  ALLOC MISMATCH {m[0]} (obj={m[1]}, bud={m[2]}): pred={m[3]} (unalloc={m[5]}) vs ans={m[4]} (unalloc={m[6]})")


def main():
    conns = load_tables()
    inspect_5_varied_cases(conns)
    check_all_37_samples(conns)


if __name__ == "__main__":
    main()
