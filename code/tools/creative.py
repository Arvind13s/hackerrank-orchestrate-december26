"""Multimodal creative inspection using LLM/VLM for ad copy, CTAs, images, and video segments.

This module inspects ad creatives when creative quality or messaging could change
the budget recommendation. It uses an LLM (with optional VLM for images/video) and
falls back to rule-based inspection when no LLM is configured.
"""
from __future__ import annotations

from typing import Any

from tools.db import ToolContext, get_default_context
from tools.llm_client import call_json_llm


def _format_video_segments(segments: list[dict[str, Any]]) -> str:
    if not segments:
        return "No video segment metrics available."
    lines = []
    for seg in segments:
        lines.append(
            f"  {seg['time_range_mm_ss']}: playbacks {seg['playbacks_at_start']} -> {seg['playbacks_at_end']}, "
            f"CTA clicks {seg['cta_clicks']}, reported {seg['reported_on']}"
        )
    return "\n".join(lines)


def _media_types(media_paths: list[str]) -> tuple[bool, bool]:
    has_video = any(p.lower().endswith((".mp4", ".mov", ".webm")) for p in media_paths)
    has_image = any(p.lower().endswith((".jpg", ".jpeg", ".png", ".webp")) for p in media_paths)
    return has_video, has_image


def inspect_creative(
    ad: dict[str, Any],
    video_segments: list[dict[str, Any]] | None,
    request: dict[str, Any],
    brief: dict[str, Any],
    ctx: ToolContext | None = None,
    allow_llm: bool = True,
) -> dict[str, Any]:
    """Inspect a single ad's creative and recommend changes if warranted.

    Returns a dict with:
      - recommendations: list of creative_recommendation JSON objects
      - source_ids: list of source IDs cited (ad_id, segment_report_ids, etc.)
    """
    c = ctx or get_default_context()
    source_ids: list[str] = [ad["source_id"]]

    media_paths = ad.get("media_paths") or []
    has_video, has_image = _media_types(media_paths)

    seg_info = ""
    if video_segments:
        seg_info = _format_video_segments(video_segments)
        source_ids.extend(s["source_id"] for s in video_segments)

    prompt = _build_creative_prompt(ad, seg_info, request, brief, has_video, has_image)

    recommendations: list[dict[str, Any]] = []

    if not allow_llm:
        recommendations = _rule_based_creative(ad, video_segments, request)
    else:
        try:
            llm_result = call_json_llm(prompt, role="creative_inspector")
            recs = llm_result.get("creative_recommendations", [])
            if not isinstance(recs, list):
                recs = []
            for rec in recs:
                entry = {
                    "ad_variant_id": rec.get("ad_variant_id") or ad["ad_id"],
                    "element": rec.get("element", ""),
                    "proposed_change": rec.get("proposed_change", ""),
                    "reference": rec.get("reference"),
                    "reason": rec.get("reason", ""),
                    "source_id": rec.get("source_id") or ad["source_id"],
                }
                if entry["element"] and entry["proposed_change"]:
                    recommendations.append(entry)
                    if rec.get("source_id"):
                        source_ids.append(rec["source_id"])
        except Exception:
            recommendations = _rule_based_creative(ad, video_segments, request)

    c.ledger.record(
        "inspect_creative",
        {"ad_id": ad["ad_id"], "has_video": has_video, "has_image": has_image},
        sorted(set(source_ids)),
    )

    return {
        "ad_id": ad["ad_id"],
        "recommendations": recommendations,
        "source_ids": sorted(set(source_ids)),
    }


def _build_creative_prompt(
    ad: dict[str, Any],
    seg_info: str,
    request: dict[str, Any],
    brief: dict[str, Any],
    has_video: bool,
    has_image: bool,
) -> str:
    lines = [
        "You are a marketing creative analyst. Review the ad creative and campaign context below.",
        "Decide whether a creative change (edit or keep) would improve the campaign's primary objective.",
        "Return a JSON object with key 'creative_recommendations' (array of objects).",
        "",
        "AD:",
        f"  ad_id: {ad['ad_id']}",
        f"  brand: {ad['brand']}",
        f"  ad_copy: {ad['ad_copy']}",
        f"  cta: {ad['cta']}",
        f"  media_path: {ad['media_path']}",
        f"  media_type: {'video' if has_video else 'image' if has_image else 'none'}",
        "",
        "CAMPAIGN BRIEF:",
        f"  goal: {brief.get('goal', '')}",
        f"  primary_metric: {brief.get('primary_metric', '')}",
        f"  qualifying_outcome: {brief.get('qualifying_outcome', '')}",
        "",
        "REQUEST:",
        f"  objective: {request['objective']}",
        f"  success_event: {request['success_event']}",
        f"  secondary_metric: {request['secondary_metric']} {request['secondary_operator']} {request['secondary_limit_pct']}%",
        "",
        "VIDEO SEGMENT METRICS (if video):",
        seg_info,
        "",
        "For each recommendation object, include: ad_variant_id, element, proposed_change,",
        "reference (timestamp string or null), reason, source_id.",
        'Use null ad_variant_id only for a brand-new creative idea with no base variant.',
        'Use "[]" for empty array if no creative change is recommended.',
        "Return ONLY the JSON object.",
    ]
    return "\n".join(lines)


def _rule_based_creative(
    ad: dict[str, Any],
    video_segments: list[dict[str, Any]] | None,
    request: dict[str, Any],
) -> list[dict[str, Any]]:
    """Fallback rule-based creative inspection when LLM is unavailable."""
    recs: list[dict[str, Any]] = []

    if video_segments:
        for seg in video_segments:
            start = seg["playbacks_at_start"]
            end = seg["playbacks_at_end"]
            if start > 0 and end / start < 0.7:
                recs.append(
                    {
                        "ad_variant_id": ad["ad_id"],
                        "element": "video opening",
                        "proposed_change": (
                            f"Test opening with stronger hook to reduce drop-off in "
                            f"{seg['time_range_mm_ss']}"
                        ),
                        "reference": seg["time_range_mm_ss"],
                        "reason": (
                            f"Playback dropped from {start} to {end} "
                            f"({seg['time_range_mm_ss']})"
                        ),
                        "source_id": seg["source_id"],
                    }
                )
                break

    cta = (ad.get("cta") or "").strip()
    if not cta or cta.lower() in {"shop now", "click here", "learn more"}:
        recs.append(
            {
                "ad_variant_id": ad["ad_id"],
                "element": "call to action",
                "proposed_change": (
                    f"Replace generic CTA '{cta or 'none'}' with action-oriented CTA "
                    f"tied to {request['success_event']}"
                ),
                "reference": None,
                "reason": (
                    f"Generic CTA may reduce conversion for {request['objective']}"
                ),
                "source_id": ad["source_id"],
            }
        )

    return recs
