"""Unit tests for code/creative.py (VLM schema, caching, ffmpeg sampling, segment analysis, fallback, guard)."""
from __future__ import annotations

from pathlib import Path

from creative import (
    analyze_video_segments,
    describe,
    extract_video_frames,
    find_moment,
    reset_creative_usage_records,
    sample_video_timestamps,
    verify_creative_reference,
)
from tools import EvidenceLedger, ToolContext


def test_text_only_ad_describe_and_guard(tmp_path: Path) -> None:
    ctx = ToolContext(ledger=EvidenceLedger())
    try:
        d = describe("ad_12", ctx=ctx, cache_dir=tmp_path)
        assert d["media_type"] == "text_only"
        assert d["creative_evidence"] == "full"
        assert d["cta"] == "Install Now"
        assert "Order in the Starbucks app" in d["copy"]

        ok = verify_creative_reference("ad_12", "Order in the Starbucks app", ctx=ctx, cache_dir=tmp_path)
        assert ok["valid"] is True
        bad = verify_creative_reference("ad_12", "green apron barista", ctx=ctx, cache_dir=tmp_path)
        assert bad["valid"] is False
    finally:
        ctx.close()


def test_image_ad_vlm_schema_cache_and_fallback(tmp_path: Path, monkeypatch) -> None:
    reset_creative_usage_records()
    ctx = ToolContext(ledger=EvidenceLedger())
    calls = 0

    def fake_vlm(prompt: str, imgs: list[Path]) -> dict:
        nonlocal calls
        calls += 1
        assert len(imgs) == 1
        return {
            "objects": ["storefront", "ice cream display", "chairs"],
            "people": [],
            "text_in_image": "PLOT NO.-29, GUTTA NO-170, MAHAVEER NAGAR CIDCO WALUJ MAHANAGAR ,SAMBHAJINAGAR,MAHARASHTRA-431136",
            "offer": "",
            "cta_visible": "",
            "setting": "Amul ice-cream parlour storefront",
            "product_prominence": "storefront central",
            "notable_details": ["Address in bottom banner says Sambhajinagar"],
        }

    try:
        d1 = describe("ad_167", ctx=ctx, vlm_caller=fake_vlm, cache_dir=tmp_path)
        d2 = describe("ad_167", ctx=ctx, vlm_caller=fake_vlm, cache_dir=tmp_path)
        assert calls == 1  # disk cache hit on second call
        assert d1["creative_evidence"] == "full"
        assert "SAMBHAJINAGAR" in d1["image_descriptions"][0]["text_in_image"]
        assert d2["usage"]["cached_calls"] == 1

        assert verify_creative_reference("ad_167", "SAMBHAJINAGAR", ctx=ctx, vlm_caller=fake_vlm, cache_dir=tmp_path)["valid"] is True
        assert verify_creative_reference("ad_167", "nonexistent pizza box", ctx=ctx, vlm_caller=fake_vlm, cache_dir=tmp_path)["valid"] is False

        # Fallback without credentials -> creative_evidence == "limited"
        for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "VLM_MODEL", "LLM_MODEL"):
            monkeypatch.delenv(k, raising=False)
        d_lim = describe("ad_06", ctx=ctx, cache_dir=tmp_path)
        assert d_lim["creative_evidence"] == "limited"
        assert verify_creative_reference("ad_06", "Give the gift of whoa!", ctx=ctx, cache_dir=tmp_path)["valid"] is False
    finally:
        ctx.close()


def test_video_sampling_segment_math_and_find_moment(tmp_path: Path) -> None:
    ctx = ToolContext(ledger=EvidenceLedger())
    try:
        # Check denser sampling around segment bounds
        segs = [
            {"segment_start_ms": 0, "segment_end_ms": 3000},
            {"segment_start_ms": 3000, "segment_end_ms": 4000},
        ]
        ts = sample_video_timestamps(10.0, segs, max_frames=20)
        assert 1.5 in ts and 3.5 in ts  # midpoints of flagged segments

        # Real ffmpeg extraction on Starbucks ad_13
        vid_path = Path("dataset/media/starbucks/scheduled-pickup-1094349916323568.mp4")
        ext = extract_video_frames(vid_path, segs, max_frames=12, cache_dir=tmp_path)
        assert ext["ffmpeg_available"] is True
        assert len(ext["frames"]) >= 10
        assert Path(ext["frames"][0]["frame_path"]).exists()

        def fake_video_vlm(prompt: str, frames: list[Path]) -> dict:
            assert len(frames) >= 10
            return {
                "video_description": "Starbucks Rewards mobile order-ahead spot.",
                "timestamped_moments": [
                    {
                        "timestamp_mm_ss": "00:00",
                        "time_range_mm_ss": "00:00–00:01",
                        "description": "Woman smiling holding iced green matcha drink.",
                        "text_on_screen": "Coffee break? We've got you.",
                        "objects": ["iced drink"],
                        "product_shown": True,
                    },
                    {
                        "timestamp_mm_ss": "00:03",
                        "time_range_mm_ss": "00:03–00:04",
                        "description": "Close-up phone shot with car keys.",
                        "text_on_screen": "Order ahead in the app",
                        "objects": ["phone", "keys"],
                        "product_shown": True,
                    },
                ],
            }

        d = describe("ad_13", delivery_id="delivery_03", as_of="2026-06-05", ctx=ctx, vlm_caller=fake_video_vlm, cache_dir=tmp_path)
        assert d["media_type"] == "video"
        assert d["creative_evidence"] == "full"
        assert d["segment_insights"]["late_product_demo_suspected"] is True
        assert d["segment_insights"]["peak_engagement_segment"]["time_range_mm_ss"] == "00:03–00:04"
        assert d["segment_insights"]["steepest_drop_off_segment"]["time_range_mm_ss"] == "00:00–00:03"

        fm = find_moment("ad_13", "phone shot", delivery_id="delivery_03", as_of="2026-06-05", ctx=ctx, vlm_caller=fake_video_vlm, cache_dir=tmp_path)
        assert fm["matches"][0]["timestamp_mm_ss"] == "00:03"

        assert verify_creative_reference("ad_13", "00:03–00:04", delivery_id="delivery_03", as_of="2026-06-05", ctx=ctx, vlm_caller=fake_video_vlm, cache_dir=tmp_path)["valid"] is True
    finally:
        ctx.close()
