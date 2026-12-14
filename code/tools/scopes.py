"""Scope and ad catalog retrieval tools."""
from __future__ import annotations

from typing import Any

from tools.briefs import get_request
from tools.db import ToolContext, get_default_context


def list_scopes(case_id: str, ctx: ToolContext | None = None) -> dict[str, Any]:
    """Return all case_scopes rows for a case_id with eligibility and spend caps."""
    c = ctx or get_default_context()
    rows = c.conn("case_scopes").execute(
        """
        SELECT scope_id, case_id, country, region, audience, platform, channel,
               device, os, language, age_band, eligible, max_spend_usd
        FROM case_scopes
        WHERE case_id = ?
        ORDER BY scope_id
        """,
        (case_id,),
    ).fetchall()

    scopes: list[dict[str, Any]] = []
    source_ids: list[str] = []
    for r in rows:
        sid = r["scope_id"]
        source_ids.append(sid)
        scopes.append(
            {
                "source_id": sid,
                "scope_id": sid,
                "case_id": r["case_id"],
                "country": r["country"],
                "region": r["region"],
                "audience": r["audience"],
                "platform": r["platform"],
                "channel": r["channel"],
                "device": r["device"],
                "os": r["os"],
                "language": r["language"],
                "age_band": r["age_band"],
                "eligible": bool(r["eligible"]),
                "max_spend_usd": float(r["max_spend_usd"])
                if r["max_spend_usd"] is not None
                else None,
            }
        )

    c.ledger.record("list_scopes", {"case_id": case_id}, source_ids)
    return {"case_id": case_id, "scopes": scopes}


def list_ads(
    case_id_or_campaign_id: str,
    source: str = "campaign",
    ctx: ToolContext | None = None,
) -> dict[str, Any]:
    """Return ad copy, CTA, and media paths for a case_id or campaign_id filtered by ad_source."""
    c = ctx or get_default_context()
    if source not in {"campaign", "peer", "all"}:
        raise ValueError(f"Invalid source filter: {source}")

    if case_id_or_campaign_id.startswith("case_"):
        req = get_request(case_id_or_campaign_id, ctx=c)
        campaign_id = req["campaign_id"]
    else:
        campaign_id = case_id_or_campaign_id

    if source == "all":
        rows = c.conn("ads").execute(
            """
            SELECT ad_id, campaign_id, ad_copy, cta, media_path, ad_source, brand
            FROM ads
            WHERE campaign_id = ?
            ORDER BY ad_id
            """,
            (campaign_id,),
        ).fetchall()
    else:
        rows = c.conn("ads").execute(
            """
            SELECT ad_id, campaign_id, ad_copy, cta, media_path, ad_source, brand
            FROM ads
            WHERE campaign_id = ? AND ad_source = ?
            ORDER BY ad_id
            """,
            (campaign_id, source),
        ).fetchall()

    ads_out: list[dict[str, Any]] = []
    source_ids: list[str] = []
    for r in rows:
        aid = r["ad_id"]
        source_ids.append(aid)
        raw_mp = r["media_path"] or ""
        media_paths = [p.strip() for p in raw_mp.splitlines() if p.strip()]
        ads_out.append(
            {
                "source_id": aid,
                "ad_id": aid,
                "campaign_id": r["campaign_id"],
                "ad_copy": r["ad_copy"] or "",
                "cta": r["cta"] or "",
                "media_path": raw_mp,
                "media_paths": media_paths,
                "ad_source": r["ad_source"],
                "brand": r["brand"],
            }
        )

    c.ledger.record(
        "list_ads",
        {"case_id_or_campaign_id": case_id_or_campaign_id, "source": source},
        source_ids,
    )
    return {"campaign_id": campaign_id, "source": source, "ads": ads_out}
