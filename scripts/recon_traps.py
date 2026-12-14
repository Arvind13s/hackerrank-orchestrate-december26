"""Reconnaissance script 3: count every data trap across the 500 scored requests (and 37 samples)."""
import csv
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

DATASET = Path("dataset")


def main() -> None:
    cs = sqlite3.connect(DATASET / "case_scopes.sqlite")
    dr = sqlite3.connect(DATASET / "delivery_report.sqlite")
    ads = sqlite3.connect(DATASET / "ads.sqlite")
    out = sqlite3.connect(DATASET / "outcome_reports.sqlite")
    sec = sqlite3.connect(DATASET / "secondary_reports.sqlite")
    al = sqlite3.connect(DATASET / "ad_limits.sqlite")
    ab = sqlite3.connect(DATASET / "ab_tests.sqlite")
    vsm = sqlite3.connect(DATASET / "video_segment_metrics.sqlite")

    ads_map = {
        r[0]: {
            "campaign_id": r[1],
            "ad_copy": r[2] or "",
            "cta": r[3] or "",
            "media_path": r[4] or "",
            "ad_source": r[5],
            "brand": r[6],
        }
        for r in ads.execute("SELECT ad_id, campaign_id, ad_copy, cta, media_path, ad_source, brand FROM ads")
    }

    # Index tables by key for fast per-case checks
    scopes_by_case = defaultdict(list)
    for r in cs.execute(
        "SELECT scope_id, case_id, country, region, audience, platform, channel, device, os, language, age_band, eligible, max_spend_usd FROM case_scopes WHERE case_id IS NOT NULL"
    ):
        scopes_by_case[r[1]].append(r)

    dels_by_scope = defaultdict(list)
    for r in dr.execute(
        "SELECT delivery_id, scope_id, delivery_date, impressions, clicks, interactions, video_starts, spend_usd, ad_id FROM delivery_report"
    ):
        dels_by_scope[r[1]].append(r)

    out_by_del = defaultdict(list)
    for r in out.execute(
        "SELECT report_id, delivery_id, event, stage, count, reported_on, settles_on, measurement_definition FROM outcome_reports"
    ):
        out_by_del[r[1]].append(r)

    sec_by_del = defaultdict(list)
    for r in sec.execute(
        "SELECT report_id, delivery_id, metric, numerator, denominator, window_days, reported_on, settles_on FROM secondary_reports"
    ):
        sec_by_del[r[1]].append(r)

    al_by_key = defaultdict(list)
    for r in al.execute(
        "SELECT limit_id, scope_id, ad_id, max_spend_usd, remaining_capacity, effective_on, reported_on, reason FROM ad_limits"
    ):
        al_by_key[(r[1], r[2])].append(r)

    ab_by_del = defaultdict(list)
    for r in ab.execute(
        "SELECT comparison_id, arm_id, delivery_id, assignment_method, changed_element, held_fixed, reported_on FROM ab_tests"
    ):
        ab_by_del[r[2]].append(r)

    vsm_by_del = defaultdict(list)
    for r in vsm.execute(
        "SELECT segment_report_id, delivery_id, segment_start_ms, segment_end_ms, playbacks_at_start, playbacks_at_end, cta_clicks, reported_on FROM video_segment_metrics"
    ):
        vsm_by_del[r[1]].append(r)

    peer_ads_by_campaign = defaultdict(list)
    for aid, info in ads_map.items():
        if info["ad_source"] == "peer":
            peer_ads_by_campaign[info["campaign_id"]].append(aid)

    def detect_copy_script_or_lang(text: str) -> str:
        if any("\uac00" <= ch <= "\ud7af" for ch in text):
            return "ko"
        if any("\u0900" <= ch <= "\u097f" for ch in text):
            return "hi"
        if any("\u0e00" <= ch <= "\u0e7f" for ch in text):
            return "th"
        if re.search(r"[áéíóúñ¿¡]", text.lower()) or any(w in text.lower().split() for w in ["para", "con", "los", "las", "una", "tu", "más", "sin"]):
            return "es"
        if any(w in text.lower().split() for w in ["pour", "avec", "les", "des", "une", "votre", "sans", "dans"]):
            return "fr"
        if any(w in text.lower().split() for w in ["für", "und", "mit", "eine", "ihre", "oder", "jetzt"]):
            return "de"
        return "en_or_ascii"

    with open(DATASET / "marketing_requests.csv", encoding="utf-8") as f:
        scored_reqs = list(csv.DictReader(f))

    traps = Counter()
    examples = defaultdict(list)

    def mark(trap_name: str, cid: str, detail: str = ""):
        traps[trap_name] += 1
        if len(examples[trap_name]) < 3:
            examples[trap_name].append((cid, detail))

    for req in scored_reqs:
        cid = req["case_id"]
        camp = req["campaign_id"]
        as_of = req["as_of"]
        ev = req["success_event"]
        sm = req["secondary_metric"]

        sc_list = scopes_by_case[cid]
        if any(s[11] == 0 for s in sc_list):
            mark("ineligible_scope (eligible=0)", cid, f"scopes={[(s[0], s[3], s[11]) for s in sc_list]}")

        # Check scope-vs-city naming or mismatched geo/audience in ad_copy / ad_limits / question
        scope_regions = {s[3] for s in sc_list if s[3]}
        scope_langs = {s[9] for s in sc_list if s[9]}

        case_dels = []
        for s in sc_list:
            case_dels.extend(dels_by_scope[s[0]])

        # Post-cutoff deliveries
        if any(d[2] > as_of for d in case_dels):
            mark("post_cutoff_delivery", cid)

        # Outcomes traps
        post_out = False
        pending_out = False
        dup_out = False
        partial_out = False
        zero_out = False

        # Secondary traps
        post_sec = False
        pending_sec = False
        dup_sec = False
        zero_den = False
        partial_sec = False

        # Ad limits traps
        post_lim_eff = False
        post_lim_rep = False
        dup_lim = False
        has_rem_cap = False
        zero_cap_reason = False
        scope_city_mismatch = False

        # Language mismatch
        lang_mismatch = False
        # AB tests & VSM traps
        post_ab = False
        post_vsm = False

        seen_ad_scopes = set()
        for d in case_dels:
            did, sid, ddate, imp, clk, inter, vstarts, spend, aid = d
            seen_ad_scopes.add((sid, aid))

            # Outcome reports
            outs = [r for r in out_by_del[did] if r[2] == ev]
            if any(r[5] > as_of for r in outs):
                post_out = True
            vis_outs = [r for r in outs if r[5] <= as_of]
            if len(vis_outs) > 1:
                dup_out = True
            if vis_outs:
                latest_o = sorted(vis_outs, key=lambda x: (x[5], x[0]), reverse=True)[0]
                if latest_o[4] is None and latest_o[6] and latest_o[6] > as_of:
                    pending_out = True
                if latest_o[4] == 0:
                    zero_out = True
                if latest_o[7] and any(w in latest_o[7].lower() for w in ["partial", "interim", "preliminary", "window"]):
                    partial_out = True

            # Secondary reports
            secs = [r for r in sec_by_del[did] if r[2] == sm]
            if any(r[6] > as_of for r in secs):
                post_sec = True
            vis_secs = [r for r in secs if r[6] <= as_of]
            if len(vis_secs) > 1:
                dup_sec = True
            if vis_secs:
                latest_s = sorted(vis_secs, key=lambda x: (x[6], x[0]), reverse=True)[0]
                if latest_s[3] is None and latest_s[7] and latest_s[7] > as_of:
                    pending_sec = True
                if latest_s[4] == 0:
                    zero_den = True
                # Check if reported_on - delivery_date < window_days
                from datetime import date
                d_dt = date.fromisoformat(ddate)
                r_dt = date.fromisoformat(latest_s[6])
                if (r_dt - d_dt).days < latest_s[5]:
                    partial_sec = True

            # AB tests & VSM
            if any(r[6] > as_of for r in ab_by_del[did]):
                post_ab = True
            if any(r[7] > as_of for r in vsm_by_del[did]):
                post_vsm = True

            # Language check
            sc_row = [s for s in sc_list if s[0] == sid][0]
            sc_lang = (sc_row[9] or "").split("-")[0].lower()
            ad_lang = detect_copy_script_or_lang(ads_map[aid]["ad_copy"])
            if sc_lang and ad_lang != "en_or_ascii" and sc_lang != ad_lang:
                lang_mismatch = True
            elif sc_lang and sc_lang != "en" and ad_lang == "en_or_ascii":
                lang_mismatch = True

        # Ad limits across case scopes
        for sid, aid in seen_ad_scopes:
            lims = al_by_key[(sid, aid)]
            if any(l[5] > as_of for l in lims):
                post_lim_eff = True
            if any(l[6] > as_of for l in lims):
                post_lim_rep = True
            vis_lims = [l for l in lims if l[5] <= as_of and l[6] <= as_of]
            if len(vis_lims) > 1:
                dup_lim = True
            if any(l[4] is not None for l in vis_lims):
                has_rem_cap = True
            if any(l[3] == 0.0 for l in vis_lims):
                zero_cap_reason = True
            for l in vis_lims:
                rsn = l[7].lower()
                if any(k in rsn for k in ["other market", "wrong", "named", "mismatch", "parlour", "store", "city"]):
                    scope_city_mismatch = True

        # Also check scope-vs-city naming: e.g., multiple scopes in same region/city with different eligibility/audience/channel, or city in ad copy vs scope.region
        reg_counts = Counter(s[3] for s in sc_list if s[3])
        if any(v > 1 for v in reg_counts.values()):
            mark("same_city_multiple_scopes", cid, f"regions={dict(reg_counts)}")

        # Peer ads available for this campaign or mentioned in question
        if peer_ads_by_campaign[camp] or "peer" in req["question"].lower() or "competitor" in req["question"].lower():
            mark("peer_ad_benchmark", cid, f"peer_ads={peer_ads_by_campaign[camp]}")

        if post_out: mark("post_cutoff_outcome_report", cid)
        if pending_out: mark("pending_outcome_settles_after_as_of", cid)
        if dup_out: mark("duplicate_outcome_reports_diff_reported_on", cid)
        if partial_out: mark("partial_window_outcome_note", cid)
        if zero_out: mark("zero_outcomes_denom_for_cpo", cid)

        if post_sec: mark("post_cutoff_secondary_report", cid)
        if pending_sec: mark("pending_secondary_settles_after_as_of", cid)
        if dup_sec: mark("duplicate_secondary_reports_diff_reported_on", cid)
        if zero_den: mark("zero_denominator_secondary", cid)
        if partial_sec: mark("partial_window_secondary (reported_on - delivery_date < window_days)", cid)

        if post_lim_eff: mark("ad_limit_effective_after_as_of", cid)
        if post_lim_rep: mark("ad_limit_reported_after_as_of", cid)
        if dup_lim: mark("duplicate_ad_limits_visible", cid)
        if has_rem_cap: mark("ad_limit_has_remaining_capacity", cid)
        if zero_cap_reason: mark("ad_limit_zero_spend_cap", cid)
        if scope_city_mismatch: mark("scope_vs_city_or_market_mismatch_in_limit", cid)

        if lang_mismatch: mark("language_mismatch_copy_vs_audience", cid)
        if post_ab: mark("post_cutoff_ab_test", cid)
        if post_vsm: mark("post_cutoff_video_segment", cid)

        # Net value with blank outcome_value_usd
        if req["objective"] == "net_value" and not req["outcome_value_usd"]:
            mark("net_value_blank_outcome_value_column", cid, req["question"][:90])

    print("TRAP COUNTS ACROSS 500 SCORED REQUESTS:")
    for k, v in traps.most_common():
        print(f"  {k}: {v} | e.g. {examples[k][:2]}")

    # Check if any sample case had remaining_capacity or duplicate reports or net_value blank
    print("\n--- Extra check: ad_limits remaining_capacity vs max_spend_usd across ALL 792 rows ---")
    both = al.execute("SELECT COUNT(*) FROM ad_limits WHERE max_spend_usd IS NOT NULL AND remaining_capacity IS NOT NULL").fetchone()[0]
    only_cap = al.execute("SELECT COUNT(*) FROM ad_limits WHERE max_spend_usd IS NULL AND remaining_capacity IS NOT NULL").fetchone()[0]
    only_spend = al.execute("SELECT COUNT(*) FROM ad_limits WHERE max_spend_usd IS NOT NULL AND remaining_capacity IS NULL").fetchone()[0]
    print(f"ad_limits: both={both}, only_remaining_capacity={only_cap}, only_max_spend_usd={only_spend}")
    if only_cap > 0:
        print("  only_remaining_capacity sample:", al.execute("SELECT * FROM ad_limits WHERE max_spend_usd IS NULL AND remaining_capacity IS NOT NULL LIMIT 3").fetchall())

    # Check if any outcome_reports or secondary_reports have settles_on <= as_of AND count/numerator IS NULL
    print("\n--- Extra check: pending settles_on <= as_of ---")
    stuck_o = 0
    stuck_s = 0
    for req in scored_reqs:
        cid, as_of, ev, sm = req["case_id"], req["as_of"], req["success_event"], req["secondary_metric"]
        for s in scopes_by_case[cid]:
            for d in dels_by_scope[s[0]]:
                vis_o = [r for r in out_by_del[d[0]] if r[2] == ev and r[5] <= as_of]
                if vis_o:
                    lo = sorted(vis_o, key=lambda x: (x[5], x[0]), reverse=True)[0]
                    if lo[4] is None and (lo[6] is None or lo[6] <= as_of):
                        stuck_o += 1
                vis_s = [r for r in sec_by_del[d[0]] if r[2] == sm and r[6] <= as_of]
                if vis_s:
                    ls = sorted(vis_s, key=lambda x: (x[6], x[0]), reverse=True)[0]
                    if ls[3] is None and (ls[7] is None or ls[7] <= as_of):
                        stuck_s += 1
    print(f"settled-past-due-but-still-null: outcome={stuck_o}, secondary={stuck_s}")


if __name__ == "__main__":
    main()
