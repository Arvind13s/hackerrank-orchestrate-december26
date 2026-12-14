"""Limits, A/B test, video segment, and peer benchmark retrieval tools."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from tools.briefs import get_request
from tools.db import ToolContext, get_default_context
from tools.performance import get_outcomes, get_secondary
from tools.scopes import list_ads, list_scopes


def _placeholders(n: int) -> str:
    return ",".join("?" for _ in range(n))


def _ms_to_mm_ss(ms: int) -> str:
    total_sec = int(round(ms / 1000.0))
    mins, secs = divmod(total_sec, 60)
    return f"{mins:02d}:{secs:02d}"


def get_limits(case_id: str, as_of: str, ctx: ToolContext | None = None) -> dict[str, Any]:
    """Return scope caps and latest effective ad_limits (effective_on <= as_of and reported_on <= as_of)."""
    c = ctx or get_default_context()
    scope_rows = c.conn("case_scopes").execute(
        "SELECT scope_id, eligible, max_spend_usd FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
        (case_id,),
    ).fetchall()

    scope_caps: list[dict[str, Any]] = []
    scope_ids: list[str] = []
    source_ids: list[str] = []
    for r in scope_rows:
        sid = r["scope_id"]
        scope_ids.append(sid)
        source_ids.append(sid)
        scope_caps.append(
            {
                "source_id": sid,
                "scope_id": sid,
                "eligible": bool(r["eligible"]),
                "max_spend_usd": float(r["max_spend_usd"])
                if r["max_spend_usd"] is not None
                else None,
            }
        )

    ad_limits_out: list[dict[str, Any]] = []
    if scope_ids:
        rows = c.conn("ad_limits").execute(
            f"""
            SELECT limit_id, scope_id, ad_id, max_spend_usd, remaining_capacity,
                   effective_on, reported_on, reason
            FROM ad_limits
            WHERE scope_id IN ({_placeholders(len(scope_ids))})
              AND reported_on <= ?
              AND effective_on <= ?
            ORDER BY scope_id, ad_id, effective_on DESC, reported_on DESC, limit_id DESC
            """,
            [*scope_ids, as_of, as_of],
        ).fetchall()

        seen: set[tuple[str, str]] = set()
        for r in rows:
            key = (r["scope_id"], r["ad_id"])
            if key in seen:
                continue
            seen.add(key)
            lid = r["limit_id"]
            source_ids.append(lid)
            ad_limits_out.append(
                {
                    "source_id": lid,
                    "limit_id": lid,
                    "scope_id": r["scope_id"],
                    "ad_id": r["ad_id"],
                    "max_spend_usd": float(r["max_spend_usd"])
                    if r["max_spend_usd"] is not None
                    else None,
                    "remaining_capacity": int(r["remaining_capacity"])
                    if r["remaining_capacity"] is not None
                    else None,
                    "effective_on": r["effective_on"],
                    "reported_on": r["reported_on"],
                    "reason": r["reason"],
                }
            )

    c.ledger.record("get_limits", {"case_id": case_id, "as_of": as_of}, source_ids)
    return {
        "case_id": case_id,
        "as_of": as_of,
        "scope_caps": scope_caps,
        "ad_limits": ad_limits_out,
    }


def get_ab_tests(case_id: str, as_of: str, ctx: ToolContext | None = None) -> dict[str, Any]:
    """Return completed A/B comparisons visible by as_of (reported_on <= as_of) with arms and deliveries."""
    c = ctx or get_default_context()
    scope_rows = c.conn("case_scopes").execute(
        "SELECT scope_id FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
        (case_id,),
    ).fetchall()
    scope_ids = [r["scope_id"] for r in scope_rows]
    if not scope_ids:
        c.ledger.record("get_ab_tests", {"case_id": case_id, "as_of": as_of}, [])
        return {"case_id": case_id, "as_of": as_of, "comparisons": []}

    del_rows = c.conn("delivery_report").execute(
        f"""
        SELECT delivery_id, scope_id, ad_id, delivery_date, spend_usd
        FROM delivery_report
        WHERE scope_id IN ({_placeholders(len(scope_ids))})
          AND delivery_date <= ?
        """,
        [*scope_ids, as_of],
    ).fetchall()
    del_map = {r["delivery_id"]: dict(r) for r in del_rows}
    if not del_map:
        c.ledger.record("get_ab_tests", {"case_id": case_id, "as_of": as_of}, [])
        return {"case_id": case_id, "as_of": as_of, "comparisons": []}

    ab_rows = c.conn("ab_tests").execute(
        f"""
        SELECT comparison_id, arm_id, delivery_id, assignment_method,
               changed_element, held_fixed, reported_on
        FROM ab_tests
        WHERE delivery_id IN ({_placeholders(len(del_map))})
          AND reported_on <= ?
        ORDER BY comparison_id, arm_id, delivery_id
        """,
        [*del_map.keys(), as_of],
    ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    source_ids: list[str] = []
    for r in ab_rows:
        comp_id = r["comparison_id"]
        did = r["delivery_id"]
        source_ids.extend([comp_id, did])
        comp = grouped.setdefault(
            comp_id,
            {
                "source_id": comp_id,
                "comparison_id": comp_id,
                "reported_on": r["reported_on"],
                "changed_element": r["changed_element"],
                "held_fixed": r["held_fixed"],
                "arms": defaultdict(lambda: {"delivery_ids": [], "deliveries": [], "assignment_method": ""}),
            },
        )
        arm = comp["arms"][r["arm_id"]]
        arm["assignment_method"] = r["assignment_method"]
        arm["delivery_ids"].append(did)
        arm["deliveries"].append(del_map[did])

    comparisons: list[dict[str, Any]] = []
    for comp_id, comp in grouped.items():
        arms_list = []
        for arm_id, arm_data in sorted(comp["arms"].items()):
            arms_list.append(
                {
                    "arm_id": arm_id,
                    "delivery_ids": arm_data["delivery_ids"],
                    "deliveries": arm_data["deliveries"],
                    "assignment_method": arm_data["assignment_method"],
                }
            )
        comparisons.append(
            {
                "source_id": comp["source_id"],
                "comparison_id": comp_id,
                "reported_on": comp["reported_on"],
                "changed_element": comp["changed_element"],
                "held_fixed": comp["held_fixed"],
                "arms": arms_list,
            }
        )

    c.ledger.record("get_ab_tests", {"case_id": case_id, "as_of": as_of}, source_ids)
    return {"case_id": case_id, "as_of": as_of, "comparisons": comparisons}


def get_video_segments(
    delivery_id: str,
    as_of: str | None = None,
    ctx: ToolContext | None = None,
) -> dict[str, Any]:
    """Return video segment metrics for delivery_id with ms ranges converted to mm:ss."""
    c = ctx or get_default_context()
    sql = (
        "SELECT segment_report_id, delivery_id, segment_start_ms, segment_end_ms, "
        "playbacks_at_start, playbacks_at_end, cta_clicks, reported_on "
        "FROM video_segment_metrics WHERE delivery_id = ?"
    )
    params: list[Any] = [delivery_id]
    if as_of is not None:
        sql += " AND reported_on <= ?"
        params.append(as_of)
    sql += " ORDER BY segment_start_ms ASC, segment_report_id ASC"

    rows = c.conn("video_segment_metrics").execute(sql, params).fetchall()
    segments: list[dict[str, Any]] = []
    source_ids: list[str] = []
    for r in rows:
        srid = r["segment_report_id"]
        source_ids.append(srid)
        start_ms = int(r["segment_start_ms"])
        end_ms = int(r["segment_end_ms"])
        start_mm_ss = _ms_to_mm_ss(start_ms)
        end_mm_ss = _ms_to_mm_ss(end_ms)
        segments.append(
            {
                "source_id": srid,
                "segment_report_id": srid,
                "delivery_id": r["delivery_id"],
                "segment_start_ms": start_ms,
                "segment_end_ms": end_ms,
                "start_mm_ss": start_mm_ss,
                "end_mm_ss": end_mm_ss,
                "time_range_mm_ss": f"{start_mm_ss}–{end_mm_ss}",
                "playbacks_at_start": int(r["playbacks_at_start"]),
                "playbacks_at_end": int(r["playbacks_at_end"]),
                "cta_clicks": int(r["cta_clicks"]) if r["cta_clicks"] is not None else None,
                "reported_on": r["reported_on"],
            }
        )

    c.ledger.record(
        "get_video_segments",
        {"delivery_id": delivery_id, "as_of": as_of},
        source_ids,
    )
    return {"delivery_id": delivery_id, "as_of": as_of, "segments": segments}


def _lang_base(lang: str | None) -> str:
    return (lang or "").split("-")[0].strip().lower()


def get_peers(
    case_id: str,
    as_of: str | None = None,
    ctx: ToolContext | None = None,
) -> dict[str, Any]:
    """Return peer ads, deliveries, and outcomes for case_id's campaign flagged for metadata comparability."""
    c = ctx or get_default_context()
    req = get_request(case_id, ctx=c)
    cutoff = as_of or req["as_of"]
    client_scopes_res = list_scopes(case_id, ctx=c)
    eligible_client_scopes = [s for s in client_scopes_res["scopes"] if s["eligible"]]
    ref_scopes = eligible_client_scopes or client_scopes_res["scopes"]

    peer_ads_res = list_ads(req["campaign_id"], source="peer", ctx=c)
    peer_ads = peer_ads_res["ads"]
    if not peer_ads:
        c.ledger.record("get_peers", {"case_id": case_id, "as_of": cutoff}, [])
        return {"case_id": case_id, "as_of": cutoff, "peers": []}

    ad_ids = [a["ad_id"] for a in peer_ads]
    ad_by_id = {a["ad_id"]: a for a in peer_ads}

    del_rows = c.conn("delivery_report").execute(
        f"""
        SELECT delivery_id, scope_id, delivery_date, impressions, clicks,
               interactions, video_starts, spend_usd, ad_id
        FROM delivery_report
        WHERE ad_id IN ({_placeholders(len(ad_ids))})
          AND delivery_date <= ?
        ORDER BY ad_id, delivery_id
        """,
        [*ad_ids, cutoff],
    ).fetchall()

    peer_scope_ids = sorted({r["scope_id"] for r in del_rows})
    peer_scope_map: dict[str, dict[str, Any]] = {}
    if peer_scope_ids:
        sc_rows = c.conn("case_scopes").execute(
            f"""
            SELECT scope_id, case_id, country, region, audience, platform, channel,
                   device, os, language, age_band, eligible, max_spend_usd
            FROM case_scopes
            WHERE scope_id IN ({_placeholders(len(peer_scope_ids))})
            """,
            peer_scope_ids,
        ).fetchall()
        for sr in sc_rows:
            peer_scope_map[sr["scope_id"]] = dict(sr)

    peer_del_ids = [r["delivery_id"] for r in del_rows]
    outcomes_by_del: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if peer_del_ids:
        out_res = get_outcomes(peer_del_ids, cutoff, event=None, ctx=c)
        for o in out_res["outcomes"]:
            outcomes_by_del[o["delivery_id"]].append(o)

    sec_by_del: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if peer_del_ids:
        sec_res = get_secondary(peer_del_ids, cutoff, metric=None, ctx=c)
        for s in sec_res["secondary_reports"]:
            sec_by_del[s["delivery_id"]].append(s)

    # Check client secondary window_days for comparison
    client_dels = c.conn("delivery_report").execute(
        f"SELECT delivery_id FROM delivery_report WHERE scope_id IN ({_placeholders(len(ref_scopes))}) AND delivery_date <= ?"
        if ref_scopes
        else "SELECT delivery_id FROM delivery_report WHERE 0",
        [*[s["scope_id"] for s in ref_scopes], cutoff] if ref_scopes else [],
    ).fetchall()
    client_del_ids = [r["delivery_id"] for r in client_dels]
    client_windows: set[int] = set()
    if client_del_ids:
        csec = get_secondary(client_del_ids, cutoff, metric=req["secondary_metric"], ctx=c)
        for s in csec["secondary_reports"]:
            if s["window_days"] is not None:
                client_windows.add(int(s["window_days"]))

    peers_out: list[dict[str, Any]] = []
    source_ids: list[str] = []
    for d in del_rows:
        did = d["delivery_id"]
        sid = d["scope_id"]
        aid = d["ad_id"]
        psc = peer_scope_map.get(sid, {})
        d_outs = outcomes_by_del.get(did, [])
        d_secs = sec_by_del.get(did, [])
        matching_outcome = next(
            (o for o in d_outs if o["event"] == req["success_event"] and o["status"] == "confirmed"),
            None,
        )
        matching_sec = next(
            (s for s in d_secs if s["metric"] == req["secondary_metric"] and s["status"] == "confirmed"),
            None,
        )

        # Metadata comparability checks
        comparable_goal = matching_outcome is not None
        peer_aud = (psc.get("audience") or "").strip().lower()
        peer_lang = _lang_base(psc.get("language"))
        peer_country = (psc.get("country") or "").strip().lower()
        peer_channel = (psc.get("channel") or "").strip().lower()

        comparable_audience = any(
            (cs["audience"] or "").strip().lower() == peer_aud
            and (not _lang_base(cs["language"]) or not peer_lang or _lang_base(cs["language"]) == peer_lang)
            for cs in ref_scopes
        )
        comparable_market_channel = any(
            (cs["country"] or "").strip().lower() == peer_country
            and (cs["channel"] or "").strip().lower() == peer_channel
            for cs in ref_scopes
        )
        if matching_sec is not None and client_windows:
            comparable_window = matching_sec["window_days"] in client_windows
        elif not d_secs:
            comparable_window = False
        else:
            comparable_window = any(
                s["window_days"] in client_windows for s in d_secs if s["window_days"] is not None
            ) if client_windows else False

        reasons: list[str] = []
        if not comparable_goal:
            reasons.append(f"Goal/event mismatch or unconfirmed (expected {req['success_event']})")
        if not comparable_audience:
            reasons.append(f"Audience/language mismatch ({psc.get('audience')}, lang={psc.get('language')})")
        if not comparable_market_channel:
            reasons.append(f"Market/channel mismatch ({psc.get('country')}/{psc.get('region')}, {psc.get('channel')})")
        if not comparable_window:
            reasons.append("Measurement window or secondary metric mismatch")

        is_comparable = (
            comparable_goal
            and comparable_audience
            and comparable_market_channel
            and comparable_window
        )

        source_ids.extend([aid, sid, did])
        peers_out.append(
            {
                "source_id": did,
                "ad_id": aid,
                "brand": ad_by_id[aid]["brand"],
                "ad_copy": ad_by_id[aid]["ad_copy"],
                "cta": ad_by_id[aid]["cta"],
                "media_paths": ad_by_id[aid]["media_paths"],
                "scope": {
                    "source_id": sid,
                    "scope_id": sid,
                    "country": psc.get("country"),
                    "region": psc.get("region"),
                    "audience": psc.get("audience"),
                    "platform": psc.get("platform"),
                    "channel": psc.get("channel"),
                    "language": psc.get("language"),
                },
                "delivery": {
                    "source_id": did,
                    "delivery_id": did,
                    "delivery_date": d["delivery_date"],
                    "impressions": int(d["impressions"]),
                    "clicks": int(d["clicks"]),
                    "spend_usd": float(d["spend_usd"]),
                },
                "outcomes": d_outs,
                "secondary_reports": d_secs,
                "comparable_goal": comparable_goal,
                "comparable_audience": comparable_audience,
                "comparable_window": comparable_window,
                "comparable_market_channel": comparable_market_channel,
                "comparable": is_comparable,
                "comparability_status": "comparable" if is_comparable else "not comparable",
                "incomparability_reasons": reasons,
            }
        )

    c.ledger.record("get_peers", {"case_id": case_id, "as_of": cutoff}, source_ids)
    return {"case_id": case_id, "as_of": cutoff, "peers": peers_out}
