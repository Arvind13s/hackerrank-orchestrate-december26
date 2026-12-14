"""Delivery, outcome, and secondary metric retrieval tools with strict as_of cutoffs."""
from __future__ import annotations

from datetime import date
from typing import Any

from tools.db import ToolContext, get_default_context


def _placeholders(n: int) -> str:
    return ",".join("?" for _ in range(n))


def get_deliveries(
    case_id: str,
    as_of: str,
    scope_id: str | None = None,
    ad_id: str | None = None,
    ctx: ToolContext | None = None,
) -> dict[str, Any]:
    """Return delivery rows for case_id with delivery_date <= as_of."""
    c = ctx or get_default_context()
    scope_rows = c.conn("case_scopes").execute(
        "SELECT scope_id FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
        (case_id,),
    ).fetchall()
    case_scope_ids = [r["scope_id"] for r in scope_rows]
    if not case_scope_ids:
        c.ledger.record(
            "get_deliveries",
            {"case_id": case_id, "as_of": as_of, "scope_id": scope_id, "ad_id": ad_id},
            [],
        )
        return {"case_id": case_id, "as_of": as_of, "deliveries": []}

    if scope_id is not None:
        if scope_id not in case_scope_ids:
            c.ledger.record(
                "get_deliveries",
                {"case_id": case_id, "as_of": as_of, "scope_id": scope_id, "ad_id": ad_id},
                [],
            )
            return {"case_id": case_id, "as_of": as_of, "deliveries": []}
        target_scopes = [scope_id]
    else:
        target_scopes = case_scope_ids

    sql = (
        f"SELECT delivery_id, scope_id, delivery_date, impressions, clicks, "
        f"interactions, video_starts, spend_usd, ad_id "
        f"FROM delivery_report "
        f"WHERE scope_id IN ({_placeholders(len(target_scopes))}) "
        f"AND delivery_date <= ?"
    )
    params: list[Any] = [*target_scopes, as_of]
    if ad_id is not None:
        sql += " AND ad_id = ?"
        params.append(ad_id)
    sql += " ORDER BY scope_id, ad_id, delivery_date, delivery_id"

    rows = c.conn("delivery_report").execute(sql, params).fetchall()
    deliveries: list[dict[str, Any]] = []
    source_ids: list[str] = []
    for r in rows:
        did = r["delivery_id"]
        source_ids.append(did)
        deliveries.append(
            {
                "source_id": did,
                "delivery_id": did,
                "scope_id": r["scope_id"],
                "ad_id": r["ad_id"],
                "delivery_date": r["delivery_date"],
                "impressions": int(r["impressions"]),
                "clicks": int(r["clicks"]),
                "interactions": int(r["interactions"])
                if r["interactions"] is not None
                else None,
                "video_starts": int(r["video_starts"])
                if r["video_starts"] is not None
                else None,
                "spend_usd": float(r["spend_usd"]),
            }
        )

    c.ledger.record(
        "get_deliveries",
        {"case_id": case_id, "as_of": as_of, "scope_id": scope_id, "ad_id": ad_id},
        source_ids,
    )
    return {"case_id": case_id, "as_of": as_of, "deliveries": deliveries}


def get_outcomes(
    delivery_ids: list[str],
    as_of: str,
    event: str | None = None,
    ctx: ToolContext | None = None,
) -> dict[str, Any]:
    """Return latest outcome/funnel reports at or before as_of, preserving pending/partial/unavailable status."""
    c = ctx or get_default_context()
    if not delivery_ids:
        c.ledger.record(
            "get_outcomes",
            {"delivery_ids": [], "as_of": as_of, "event": event},
            [],
        )
        return {"as_of": as_of, "outcomes": []}

    sql = (
        f"SELECT report_id, delivery_id, event, stage, count, reported_on, "
        f"settles_on, measurement_definition "
        f"FROM outcome_reports "
        f"WHERE delivery_id IN ({_placeholders(len(delivery_ids))}) "
        f"AND reported_on <= ?"
    )
    params: list[Any] = [*delivery_ids, as_of]
    if event is not None:
        sql += " AND event = ?"
        params.append(event)
    sql += " ORDER BY delivery_id, event, reported_on DESC, report_id DESC"

    rows = c.conn("outcome_reports").execute(sql, params).fetchall()

    latest_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        key = (r["delivery_id"], r["event"])
        if key in latest_by_key:
            continue
        cnt = int(r["count"]) if r["count"] is not None else None
        settles_on = r["settles_on"]
        mdef = r["measurement_definition"] or ""
        if cnt is None:
            status = "pending" if (settles_on is None or settles_on > as_of) else "unavailable"
        elif "partial" in mdef.lower():
            status = "partial_window"
        else:
            status = "confirmed"

        latest_by_key[key] = {
            "source_id": r["report_id"],
            "report_id": r["report_id"],
            "delivery_id": r["delivery_id"],
            "event": r["event"],
            "stage": r["stage"],
            "count": cnt,
            "status": status,
            "reported_on": r["reported_on"],
            "settles_on": settles_on,
            "measurement_definition": r["measurement_definition"],
        }

    if event is not None:
        for did in delivery_ids:
            if (did, event) not in latest_by_key:
                latest_by_key[(did, event)] = {
                    "source_id": None,
                    "report_id": None,
                    "delivery_id": did,
                    "event": event,
                    "stage": "outcome",
                    "count": None,
                    "status": "unavailable",
                    "reported_on": None,
                    "settles_on": None,
                    "measurement_definition": None,
                }

    outcomes = list(latest_by_key.values())
    source_ids = [o["source_id"] for o in outcomes if o["source_id"]]
    c.ledger.record(
        "get_outcomes",
        {"delivery_ids": list(delivery_ids), "as_of": as_of, "event": event},
        source_ids,
    )
    return {"as_of": as_of, "outcomes": outcomes}


def get_secondary(
    delivery_ids: list[str],
    as_of: str,
    metric: str | None = None,
    ctx: ToolContext | None = None,
) -> dict[str, Any]:
    """Return latest secondary metric reports at or before as_of with confirmed/pending/partial_window/unavailable status."""
    c = ctx or get_default_context()
    if not delivery_ids:
        c.ledger.record(
            "get_secondary",
            {"delivery_ids": [], "as_of": as_of, "metric": metric},
            [],
        )
        return {"as_of": as_of, "secondary_reports": []}

    # Fetch delivery_date for window completeness checks
    del_rows = c.conn("delivery_report").execute(
        f"SELECT delivery_id, delivery_date FROM delivery_report "
        f"WHERE delivery_id IN ({_placeholders(len(delivery_ids))})",
        list(delivery_ids),
    ).fetchall()
    del_dates = {r["delivery_id"]: r["delivery_date"] for r in del_rows}

    sql = (
        f"SELECT report_id, delivery_id, metric, numerator, denominator, "
        f"window_days, reported_on, settles_on "
        f"FROM secondary_reports "
        f"WHERE delivery_id IN ({_placeholders(len(delivery_ids))}) "
        f"AND reported_on <= ?"
    )
    params: list[Any] = [*delivery_ids, as_of]
    if metric is not None:
        sql += " AND metric = ?"
        params.append(metric)
    sql += " ORDER BY delivery_id, metric, reported_on DESC, report_id DESC"

    rows = c.conn("secondary_reports").execute(sql, params).fetchall()

    latest_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        key = (r["delivery_id"], r["metric"])
        if key in latest_by_key:
            continue
        num = int(r["numerator"]) if r["numerator"] is not None else None
        den = int(r["denominator"]) if r["denominator"] is not None else None
        win_days = int(r["window_days"])
        settles_on = r["settles_on"]
        rep_on = r["reported_on"]
        del_dt = del_dates.get(r["delivery_id"])

        if num is None:
            status = "pending" if (settles_on is None or settles_on > as_of) else "unavailable"
            val_pct = None
        elif den is None or den == 0:
            status = "unavailable"
            val_pct = None
        else:
            val_pct = round(100.0 * num / den, 2)
            if del_dt and (date.fromisoformat(rep_on) - date.fromisoformat(del_dt)).days < win_days:
                status = "partial_window"
            else:
                status = "confirmed"

        latest_by_key[key] = {
            "source_id": r["report_id"],
            "report_id": r["report_id"],
            "delivery_id": r["delivery_id"],
            "metric": r["metric"],
            "numerator": num,
            "denominator": den,
            "value_pct": val_pct,
            "window_days": win_days,
            "status": status,
            "reported_on": rep_on,
            "settles_on": settles_on,
        }

    if metric is not None:
        for did in delivery_ids:
            if (did, metric) not in latest_by_key:
                latest_by_key[(did, metric)] = {
                    "source_id": None,
                    "report_id": None,
                    "delivery_id": did,
                    "metric": metric,
                    "numerator": None,
                    "denominator": None,
                    "value_pct": None,
                    "window_days": None,
                    "status": "unavailable",
                    "reported_on": None,
                    "settles_on": None,
                }

    reports = list(latest_by_key.values())
    source_ids = [r["source_id"] for r in reports if r["source_id"]]
    c.ledger.record(
        "get_secondary",
        {"delivery_ids": list(delivery_ids), "as_of": as_of, "metric": metric},
        source_ids,
    )
    return {"as_of": as_of, "secondary_reports": reports}
