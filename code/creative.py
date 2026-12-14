"""Multimodal creative descriptor, ffmpeg frame sampler, segment analyzer, and hallucination guard."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from pydantic import BaseModel, Field

CODE_ROOT = Path(__file__).resolve().parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from config import CACHE_DIR, DATASET_DIR, get_llm_settings, model_problem  # noqa: E402
from tools import EvidenceLedger, ToolContext, get_video_segments  # noqa: E402
from usage_logger import (  # noqa: E402
    SpendCapExceeded,
    check_spend_cap,
    llm_call_slot,
    log_usage,
    mark_provider_exhausted,
)

_CREATIVE_USAGE_LOCK = threading.Lock()
_CREATIVE_USAGE: list[dict[str, Any]] = []

_VLM_KEY_LOCKS: dict[str, threading.Lock] = {}
_VLM_KEY_LOCKS_GUARD = threading.Lock()


def _vlm_key_lock(key: str) -> threading.Lock:
    """Return a process-wide lock per creative cache key (dedupes concurrent describes)."""
    with _VLM_KEY_LOCKS_GUARD:
        lock = _VLM_KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _VLM_KEY_LOCKS[key] = lock
        return lock


class ImageDescriptionSchema(BaseModel):
    """Strict JSON schema for VLM image inspection."""

    objects: list[str] = Field(default_factory=list)
    people: list[str] = Field(default_factory=list)
    text_in_image: str = ""
    offer: str = ""
    cta_visible: str = ""
    setting: str = ""
    product_prominence: str = ""
    notable_details: list[str] = Field(default_factory=list)


class VideoMomentSchema(BaseModel):
    """Strict schema for one timestamped scene in a video creative."""

    timestamp_mm_ss: str
    time_range_mm_ss: str = ""
    description: str
    text_on_screen: str = ""
    objects: list[str] = Field(default_factory=list)
    product_shown: bool = False


class VideoDescriptionSchema(BaseModel):
    """Strict JSON schema for VLM video frame-batch inspection."""

    video_description: str = ""
    timestamped_moments: list[VideoMomentSchema] = Field(default_factory=list)


def get_creative_usage_records() -> list[dict[str, Any]]:
    """Return recorded VLM call/token usage records."""
    with _CREATIVE_USAGE_LOCK:
        return list(_CREATIVE_USAGE)


def reset_creative_usage_records() -> None:
    """Reset recorded VLM usage records."""
    with _CREATIVE_USAGE_LOCK:
        _CREATIVE_USAGE.clear()


def _record_vlm_usage(
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached: bool,
    media_kind: str,
    cost_usd: float | None = None,
) -> None:
    log_usage("creative", provider, model, f"vlm:{media_kind}", input_tokens, output_tokens, cached, cost_usd=cost_usd)
    with _CREATIVE_USAGE_LOCK:
        _CREATIVE_USAGE.append(
            {
                "role": "vlm",
                "media_kind": media_kind,
                "provider": provider,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cached": cached,
            }
        )


def find_ffmpeg_exe() -> str | None:
    """Locate system ffmpeg or bundled imageio-ffmpeg binary."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg

        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and Path(bundled).exists():
            return bundled
    except Exception:
        pass
    return None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _ms_to_mm_ss(ms: int) -> str:
    total_sec = int(round(ms / 1000.0))
    mins, secs = divmod(total_sec, 60)
    return f"{mins:02d}:{secs:02d}"


def _sec_to_mm_ss(sec: float) -> str:
    total_sec = int(round(sec))
    mins, secs_rem = divmod(total_sec, 60)
    return f"{mins:02d}:{secs_rem:02d}"


def _probe_video_duration_seconds(ffmpeg_exe: str, video_path: Path) -> float:
    proc = subprocess.run([ffmpeg_exe, "-i", str(video_path)], capture_output=True, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
    if not m:
        return 0.0
    hours, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return hours * 3600 + mins * 60 + secs


def sample_video_timestamps(
    duration_s: float,
    segments: list[dict[str, Any]],
    max_frames: int = 20,
) -> list[float]:
    """Sample at 1 fps (capped) plus denser points around video_segment_metrics bounds."""
    if duration_s <= 0:
        return [0.0]

    # Priority points: start/mid/end of flagged video_segment_metrics
    priority: list[float] = []
    for seg in segments:
        s_sec = seg["segment_start_ms"] / 1000.0
        e_sec = min(duration_s, seg["segment_end_ms"] / 1000.0)
        mid_sec = (s_sec + e_sec) / 2.0
        priority.extend([round(s_sec, 2), round(mid_sec, 2), round(max(0.0, e_sec - 0.1), 2)])

    # Uniform 1 fps grid (or coarser stride if longer than max_frames)
    n_1fps = int(duration_s) + 1
    if n_1fps <= max_frames:
        grid = [float(t) for t in range(n_1fps)]
    else:
        step = duration_s / max(1, max_frames - 1)
        grid = [round(i * step, 2) for i in range(max_frames)]

    merged = sorted({t for t in (priority + grid) if 0.0 <= t <= duration_s})
    if len(merged) <= max_frames:
        return merged

    # Keep priority points first, then evenly fill up to max_frames
    selected = sorted(set(priority))[:max_frames]
    if len(selected) < max_frames:
        for t in grid:
            if len(selected) >= max_frames:
                break
            if all(abs(t - ex) >= 0.4 for ex in selected):
                selected.append(t)
    return sorted(selected)


def extract_video_frames(
    video_path: Path,
    segments: list[dict[str, Any]],
    max_frames: int = 20,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Extract timestamped JPEG frames using ffmpeg and cache them on disk by video hash."""
    ffmpeg_exe = find_ffmpeg_exe()
    if not ffmpeg_exe:
        return {"ffmpeg_available": False, "duration_s": 0.0, "frames": []}

    vhash = _sha256_bytes(video_path.read_bytes())
    duration_s = _probe_video_duration_seconds(ffmpeg_exe, video_path)
    timestamps = sample_video_timestamps(duration_s, segments, max_frames=max_frames)

    frames_dir = (cache_dir or CACHE_DIR) / "frames" / vhash
    frames_dir.mkdir(parents=True, exist_ok=True)
    frames: list[dict[str, Any]] = []
    for idx, ts in enumerate(timestamps):
        out_jpg = frames_dir / f"frame_{idx:02d}_{int(round(ts * 1000)):06d}ms.jpg"
        if not out_jpg.exists():
            subprocess.run(
                [
                    ffmpeg_exe,
                    "-y",
                    "-ss",
                    f"{ts:.2f}",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "3",
                    str(out_jpg),
                ],
                capture_output=True,
                check=False,
            )
        if out_jpg.exists():
            frames.append(
                {
                    "timestamp_s": ts,
                    "timestamp_mm_ss": _sec_to_mm_ss(ts),
                    "frame_path": str(out_jpg),
                }
            )
    return {"ffmpeg_available": True, "duration_s": round(duration_s, 2), "frames": frames}


def _call_vlm_json(
    prompt: str,
    image_paths: list[Path],
    media_kind: str,
    cache_key_extra: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    timeout_s: float = 60.0,
    max_retries: int = 3,
    max_tokens: int = 1200,
    vlm_caller: Callable[[str, list[Path]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Call configured VLM with image parts, cached on disk by sha256(model+prompt+file_hashes)."""
    file_hashes = [_sha256_bytes(p.read_bytes()) for p in image_paths]
    if vlm_caller is not None:
        cfg = {"provider": "injected", "model": "injected", "api_key": "injected", "base_url": ""}
    else:
        cfg = get_llm_settings(role="vlm")
        if not cfg["provider"] or not cfg["model"] or not cfg["api_key"]:
            raise RuntimeError("VLM API key or model not configured in environment/.env")

    cdir = (cache_dir or CACHE_DIR) / "creative"
    cdir.mkdir(parents=True, exist_ok=True)
    cache_key = _sha256_json(
        {
            "provider": cfg["provider"],
            "model": cfg["model"],
            "prompt": prompt,
            "file_hashes": file_hashes,
            "extra": cache_key_extra or {},
        }
    )
    cpath = cdir / f"{cache_key}.json"
    if vlm_caller is None:
        problem = model_problem(cfg["model"], cfg["provider"])
        if problem:
            raise RuntimeError(f"VLM not usable: {problem}")

    with _vlm_key_lock(cache_key):
        if cpath.exists():
            cached_obj = json.loads(cpath.read_text(encoding="utf-8"))
            _record_vlm_usage(cfg["provider"], cfg["model"], 0, 0, True, media_kind)
            return cached_obj

        if vlm_caller is not None:
            parsed = vlm_caller(prompt, image_paths)
            cpath.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
            _record_vlm_usage("injected", "injected", 0, 0, False, media_kind)
            return parsed

        provider = cfg["provider"]
        model = cfg["model"]
        api_key = cfg["api_key"]
        base_url = cfg["base_url"]

        check_spend_cap()
        last_err: Exception | None = None
        for attempt in range(max_retries):
            try:
                in_tok = out_tok = 0
                cost_usd: float | None = None
                if provider == "gemini":
                    parts: list[dict[str, Any]] = [{"text": prompt}]
                    for p in image_paths:
                        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                        mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
                        parts.append({"inline_data": {"mime_type": mime, "data": b64}})
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                    body = {
                        "contents": [{"parts": parts}],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "temperature": 0.0,
                            "maxOutputTokens": max_tokens,
                        },
                    }
                    with llm_call_slot():
                        resp = httpx.post(url, json=body, timeout=timeout_s)
                else:
                    content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
                    for p in image_paths:
                        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                        mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
                        content_parts.append(
                            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
                        )
                    url = f"{base_url.rstrip('/')}/chat/completions"
                    headers = {
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "X-Title": "HackerRank Orchestrate Dec 2026",
                    }
                    body = {
                        "model": model,
                        "temperature": 0.0,
                        "max_tokens": max_tokens,
                        "response_format": {"type": "json_object"},
                        "messages": [{"role": "user", "content": content_parts}],
                    }
                    if provider == "openrouter":
                        body["reasoning"] = {"enabled": False}
                        body["usage"] = {"include": True}
                    with llm_call_slot():
                        resp = httpx.post(url, headers=headers, json=body, timeout=timeout_s)

                if resp.status_code == 429 or resp.status_code >= 500:
                    last_err = RuntimeError(f"HTTP {resp.status_code}")
                    if attempt < max_retries - 1:
                        retry_after = resp.headers.get("Retry-After")
                        try:
                            delay = max(0.5, min(30.0, float(retry_after))) if retry_after else min(16.0, 2**attempt)
                        except ValueError:
                            delay = min(16.0, 2**attempt)
                        time.sleep(delay)
                    continue
                if resp.status_code >= 400:
                    detail = ""
                    try:
                        err = resp.json().get("error")
                        if isinstance(err, dict):
                            detail = str(err.get("message") or err.get("code") or "")[:200]
                        elif isinstance(err, str):
                            detail = err[:200]
                    except Exception:  # noqa: BLE001
                        pass
                    if resp.status_code == 402:
                        # Usually a transient in-flight reservation clash; retry, then stop.
                        if attempt < max_retries - 1:
                            time.sleep(min(30.0, 5.0 * (attempt + 1)))
                            continue
                        mark_provider_exhausted(detail or "insufficient credits")
                        raise SpendCapExceeded(
                            f"{provider} cannot fund vision calls: HTTP 402"
                            + (f" - {detail}" if detail else "")
                        )
                    raise RuntimeError(
                        f"{provider} rejected vision model {model!r}: HTTP {resp.status_code}"
                        + (f" - {detail}" if detail else "")
                    )

                raw = resp.json()
                if provider == "gemini":
                    text = raw["candidates"][0]["content"]["parts"][0]["text"]
                    usage = raw.get("usageMetadata", {})
                    in_tok = int(usage.get("promptTokenCount", 0))
                    out_tok = int(usage.get("candidatesTokenCount", 0))
                else:
                    text = raw["choices"][0]["message"]["content"]
                    usage = raw.get("usage") or {}
                    in_tok = int(usage.get("prompt_tokens", 0))
                    out_tok = int(usage.get("completion_tokens", 0))
                    if usage.get("cost") is not None:
                        cost_usd = float(usage["cost"])

                parsed = json.loads(text)
                cpath.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
                _record_vlm_usage(provider, model, in_tok, out_tok, False, media_kind, cost_usd=cost_usd)
                return parsed
            except SpendCapExceeded:
                raise
            except (httpx.TimeoutException, httpx.TransportError, json.JSONDecodeError, KeyError, IndexError) as exc:
                last_err = exc
                if attempt < max_retries - 1:
                    time.sleep(min(16.0, 2**attempt))
            except RuntimeError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if attempt < max_retries - 1:
                    time.sleep(min(16.0, 2**attempt))
        raise RuntimeError(f"VLM call failed after {max_retries} attempts: {last_err}")


def _vlm_with_one_repair(
    schema: Any,
    prompt: str,
    image_paths: list[Path],
    media_kind: str,
    cache_key_extra: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    vlm_caller: Callable[[str, list[Path]], dict[str, Any]] | None = None,
) -> Any:
    """Call the VLM, validate against a Pydantic schema, and repair once on schema failure."""
    raw = _call_vlm_json(
        prompt,
        image_paths,
        media_kind=media_kind,
        cache_key_extra=cache_key_extra,
        cache_dir=cache_dir,
        vlm_caller=vlm_caller,
    )
    try:
        return schema.model_validate(raw)
    except Exception as exc:  # noqa: BLE001 - one repair attempt, then let caller fall back
        repair_prompt = (
            f"{prompt}\n\nYour previous reply failed schema validation: {str(exc)[:500]}\n"
            "Return ONLY a JSON object that exactly matches the requested keys and value types."
        )
        repaired = _call_vlm_json(
            repair_prompt,
            image_paths,
            media_kind=media_kind,
            cache_key_extra={**(cache_key_extra or {}), "repair": 1},
            cache_dir=cache_dir,
            vlm_caller=vlm_caller,
        )
        return schema.model_validate(repaired)


def analyze_video_segments(segments: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compute retention, drop-off, CTA rate, and spike/late-demo flags from video_segment_metrics."""
    if not segments:
        return [], {"late_product_demo_suspected": False, "peak_engagement_segment": None, "steepest_drop_off_segment": None}

    enriched: list[dict[str, Any]] = []
    for seg in segments:
        start_p = int(seg["playbacks_at_start"])
        end_p = int(seg["playbacks_at_end"])
        cta = int(seg["cta_clicks"]) if seg["cta_clicks"] is not None else 0
        drop = max(0, start_p - end_p)
        retention_pct = round(100.0 * end_p / start_p, 2) if start_p > 0 else 0.0
        drop_off_pct = round(100.0 * drop / start_p, 2) if start_p > 0 else 0.0
        cta_rate_pct = round(100.0 * cta / start_p, 2) if start_p > 0 else 0.0
        enriched.append(
            {
                "source_id": seg["segment_report_id"],
                "segment_report_id": seg["segment_report_id"],
                "delivery_id": seg["delivery_id"],
                "segment_start_ms": seg["segment_start_ms"],
                "segment_end_ms": seg["segment_end_ms"],
                "time_range_mm_ss": seg["time_range_mm_ss"],
                "playbacks_at_start": start_p,
                "playbacks_at_end": end_p,
                "retention_pct": retention_pct,
                "drop_off_count": drop,
                "drop_off_pct": drop_off_pct,
                "cta_clicks": seg["cta_clicks"],
                "cta_click_rate_pct": cta_rate_pct,
                "is_steepest_drop_off": False,
                "is_engagement_spike": False,
                "late_product_demo_candidate": False,
            }
        )

    steepest = max(enriched, key=lambda s: (s["drop_off_pct"], s["drop_off_count"]))
    steepest["is_steepest_drop_off"] = True

    peak_cta = max(enriched, key=lambda s: (s["cta_click_rate_pct"], s["cta_clicks"] or 0))
    if (peak_cta["cta_clicks"] or 0) > 0:
        peak_cta["is_engagement_spike"] = True

    opening = enriched[0]
    late_demo = (
        peak_cta["segment_start_ms"] > 0
        and peak_cta["cta_click_rate_pct"] > opening["cta_click_rate_pct"]
        and opening["drop_off_pct"] >= 20.0
    )
    if late_demo:
        peak_cta["late_product_demo_candidate"] = True

    insights = {
        "late_product_demo_suspected": late_demo,
        "peak_engagement_segment": {
            "source_id": peak_cta["source_id"],
            "time_range_mm_ss": peak_cta["time_range_mm_ss"],
            "cta_clicks": peak_cta["cta_clicks"],
            "cta_click_rate_pct": peak_cta["cta_click_rate_pct"],
        }
        if (peak_cta["cta_clicks"] or 0) > 0
        else None,
        "steepest_drop_off_segment": {
            "source_id": steepest["source_id"],
            "time_range_mm_ss": steepest["time_range_mm_ss"],
            "drop_off_pct": steepest["drop_off_pct"],
            "drop_off_count": steepest["drop_off_count"],
        },
    }
    return enriched, insights


def _build_reference_index(
    copy: str,
    cta: str,
    image_descriptions: list[dict[str, Any]],
    timestamped_moments: list[dict[str, Any]],
    segment_engagement: list[dict[str, Any]],
) -> list[str]:
    refs: list[str] = []
    if copy:
        refs.append(copy)
        for line in copy.splitlines():
            if line.strip():
                refs.append(line.strip())
    if cta:
        refs.append(cta)
    for img in image_descriptions:
        if img.get("text_in_image"):
            refs.append(img["text_in_image"])
        for field in ("objects", "people", "notable_details"):
            refs.extend(str(x) for x in img.get(field, []) if x)
        for field in ("offer", "cta_visible", "setting", "product_prominence"):
            if img.get(field):
                refs.append(str(img[field]))
    for m in timestamped_moments:
        for field in ("timestamp_mm_ss", "time_range_mm_ss", "description", "text_on_screen"):
            if m.get(field):
                refs.append(str(m[field]))
    for seg in segment_engagement:
        refs.append(seg["time_range_mm_ss"])
    return list(dict.fromkeys(refs))


def describe(
    ad_id: str,
    delivery_id: str | None = None,
    as_of: str | None = None,
    ctx: ToolContext | None = None,
    vlm_caller: Callable[[str, list[Path]], dict[str, Any]] | None = None,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Produce a cached structured creative description (image/video VLM + segment metrics + exact copy)."""
    c = ctx or ToolContext(ledger=EvidenceLedger())
    row = c.conn("ads").execute(
        "SELECT ad_id, campaign_id, ad_copy, cta, media_path, ad_source, brand FROM ads WHERE ad_id = ?",
        (ad_id,),
    ).fetchone()
    if row is None:
        raise KeyError(f"Unknown ad_id: {ad_id}")

    copy = row["ad_copy"] or ""
    cta = row["cta"] or ""
    raw_mp = row["media_path"] or ""
    media_paths = [p.strip() for p in raw_mp.splitlines() if p.strip()]

    # Find video segment metrics (use specified delivery_id or first delivery with segments for this ad)
    raw_segments: list[dict[str, Any]] = []
    chosen_delivery_id = delivery_id
    if chosen_delivery_id is None:
        del_rows = c.conn("delivery_report").execute(
            "SELECT delivery_id FROM delivery_report WHERE ad_id = ? ORDER BY delivery_id",
            (ad_id,),
        ).fetchall()
        for dr_row in del_rows:
            vseg = get_video_segments(dr_row["delivery_id"], as_of=as_of, ctx=c)
            if vseg["segments"]:
                chosen_delivery_id = dr_row["delivery_id"]
                raw_segments = vseg["segments"]
                break
    else:
        vseg = get_video_segments(chosen_delivery_id, as_of=as_of, ctx=c)
        raw_segments = vseg["segments"]

    seg_engagement, seg_insights = analyze_video_segments(raw_segments)

    # Determine media type
    if not media_paths:
        media_type = "text_only"
    elif any(p.lower().endswith((".mp4", ".mov", ".webm")) for p in media_paths):
        media_type = "video"
    elif len(media_paths) > 1:
        media_type = "carousel"
    else:
        media_type = "image"

    image_descriptions: list[dict[str, Any]] = []
    video_description = ""
    timestamped_moments: list[dict[str, Any]] = []
    creative_evidence = "full"
    evidence_note = ""
    sampled_frames_meta: list[dict[str, Any]] = []

    usage_before = len(get_creative_usage_records())

    if media_type == "text_only":
        creative_evidence = "full"
        evidence_note = "Text-only ad (no image/video media attached); copy and CTA are exact."
    elif media_type in {"image", "carousel"}:
        img_prompt = (
            "Inspect this ad image and return ONLY a JSON object with exact keys:\n"
            "{\n"
            '  "objects": [str],\n'
            '  "people": [str],\n'
            '  "text_in_image": str (verbatim text visible in the image),\n'
            '  "offer": str,\n'
            '  "cta_visible": str,\n'
            '  "setting": str,\n'
            '  "product_prominence": str,\n'
            '  "notable_details": [str]\n'
            "}\n"
            "Do not invent text or details not visible in the image."
        )
        for rel_p in media_paths:
            abs_p = c.dataset_dir / rel_p
            try:
                validated_obj = _vlm_with_one_repair(
                    ImageDescriptionSchema,
                    img_prompt,
                    [abs_p],
                    media_kind="image",
                    cache_dir=cache_dir,
                    vlm_caller=vlm_caller,
                )
                validated = validated_obj.model_dump()
                validated["media_path"] = rel_p
                image_descriptions.append(validated)
            except Exception as exc:
                creative_evidence = "limited"
                evidence_note = f"VLM unavailable ({exc}); visual claims restricted to ad copy/CTA."
                break
    elif media_type == "video":
        vid_rel = media_paths[0]
        vid_abs = c.dataset_dir / vid_rel
        extracted = extract_video_frames(vid_abs, raw_segments, max_frames=20, cache_dir=cache_dir)
        sampled_frames_meta = [
            {"timestamp_mm_ss": f["timestamp_mm_ss"], "timestamp_s": f["timestamp_s"]}
            for f in extracted["frames"]
        ]
        if not extracted["ffmpeg_available"] or not extracted["frames"]:
            creative_evidence = "limited"
            evidence_note = "ffmpeg frame extraction unavailable; using copy + video_segment_metrics only."
        else:
            frame_paths = [Path(f["frame_path"]) for f in extracted["frames"]]
            ts_list = [f["timestamp_mm_ss"] for f in extracted["frames"]]
            vid_prompt = (
                "Inspect these video ad frames sampled in chronological order at timestamps: "
                f"{json.dumps(ts_list)}.\n"
                "Return ONLY a JSON object with keys:\n"
                '{"video_description": str, "timestamped_moments": [{"timestamp_mm_ss": str, "time_range_mm_ss": str, "description": str, "text_on_screen": str, "objects": [str], "product_shown": bool}]}.\n'
                "Include every visible on-screen text line verbatim."
            )
            try:
                validated = _vlm_with_one_repair(
                    VideoDescriptionSchema,
                    vid_prompt,
                    frame_paths,
                    media_kind="video",
                    cache_key_extra={"timestamps": ts_list, "video_sha": _sha256_bytes(vid_abs.read_bytes())},
                    cache_dir=cache_dir,
                    vlm_caller=vlm_caller,
                )
                video_description = validated.video_description
                timestamped_moments = [m.model_dump() for m in validated.timestamped_moments]
            except Exception as exc:
                creative_evidence = "limited"
                evidence_note = (
                    f"VLM unavailable ({exc}); sampled {len(sampled_frames_meta)} frames "
                    "and fell back to copy + video_segment_metrics only."
                )

    usage_slice = get_creative_usage_records()[usage_before:]
    ref_index = _build_reference_index(
        copy=copy,
        cta=cta,
        image_descriptions=image_descriptions,
        timestamped_moments=timestamped_moments,
        segment_engagement=seg_engagement,
    )

    c.ledger.record("describe_creative", {"ad_id": ad_id, "delivery_id": chosen_delivery_id}, [ad_id])
    return {
        "source_id": ad_id,
        "ad_id": ad_id,
        "campaign_id": row["campaign_id"],
        "brand": row["brand"],
        "ad_source": row["ad_source"],
        "copy": copy,
        "cta": cta,
        "media_type": media_type,
        "media_paths": media_paths,
        "creative_evidence": creative_evidence,
        "evidence_note": evidence_note,
        "image_descriptions": image_descriptions,
        "video_description": video_description,
        "sampled_frame_timestamps": sampled_frames_meta,
        "timestamped_moments": timestamped_moments,
        "segment_delivery_id": chosen_delivery_id,
        "segment_engagement": seg_engagement,
        "segment_insights": seg_insights,
        "reference_index": ref_index,
        "usage": {
            "calls": len(usage_slice),
            "input_tokens": sum(u["input_tokens"] for u in usage_slice),
            "output_tokens": sum(u["output_tokens"] for u in usage_slice),
            "cached_calls": sum(1 for u in usage_slice if u["cached"]),
        },
    }


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 1}


def find_moment(
    ad_id: str,
    query: str,
    delivery_id: str | None = None,
    as_of: str | None = None,
    ctx: ToolContext | None = None,
    vlm_caller: Callable[[str, list[Path]], dict[str, Any]] | None = None,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Search cached timestamped moments (and segment engagement) for a visual/scene query."""
    desc = describe(
        ad_id,
        delivery_id=delivery_id,
        as_of=as_of,
        ctx=ctx,
        vlm_caller=vlm_caller,
        cache_dir=cache_dir,
    )
    q_toks = _tokens(query)
    q_low = query.lower().strip()
    matches: list[dict[str, Any]] = []

    for m in desc["timestamped_moments"]:
        hay = " ".join(
            [
                m.get("description", ""),
                m.get("text_on_screen", ""),
                " ".join(m.get("objects", [])),
            ]
        )
        h_toks = _tokens(hay)
        overlap = len(q_toks & h_toks)
        if q_low and q_low in hay.lower():
            overlap += 3
        if overlap > 0:
            matches.append(
                {
                    "source_id": ad_id,
                    "timestamp_mm_ss": m.get("timestamp_mm_ss", ""),
                    "time_range_mm_ss": m.get("time_range_mm_ss", "") or m.get("timestamp_mm_ss", ""),
                    "description": m.get("description", ""),
                    "text_on_screen": m.get("text_on_screen", ""),
                    "score": overlap,
                }
            )

    matches.sort(key=lambda x: (-x["score"], x["timestamp_mm_ss"]))
    return {
        "ad_id": ad_id,
        "query": query,
        "creative_evidence": desc["creative_evidence"],
        "matches": matches,
        "segment_engagement": desc["segment_engagement"],
    }


def _norm_ref(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("–", "-").replace("—", "-")).strip().lower()


def verify_creative_reference(
    ad_id: str,
    reference: str,
    delivery_id: str | None = None,
    as_of: str | None = None,
    ctx: ToolContext | None = None,
    vlm_caller: Callable[[str, list[Path]], dict[str, Any]] | None = None,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Hallucination guard: confirm `reference` exists in cached creative description or exact copy/segments."""
    if not reference or not reference.strip():
        return {"valid": False, "reason": "Empty creative reference"}

    desc = describe(
        ad_id,
        delivery_id=delivery_id,
        as_of=as_of,
        ctx=ctx,
        vlm_caller=vlm_caller,
        cache_dir=cache_dir,
    )
    ref_n = _norm_ref(reference)

    # 1. Exact copy / CTA match
    if ref_n in _norm_ref(desc["copy"]) or (desc["cta"] and ref_n in _norm_ref(desc["cta"])):
        return {"valid": True, "matched_in": "copy_or_cta", "creative_evidence": desc["creative_evidence"]}

    # 2. Video segment timestamp range match
    for seg in desc["segment_engagement"]:
        if ref_n == _norm_ref(seg["time_range_mm_ss"]) or ref_n in _norm_ref(seg["time_range_mm_ss"]):
            return {"valid": True, "matched_in": "segment_engagement", "creative_evidence": desc["creative_evidence"]}

    # 3. Cached VLM descriptions (only valid if creative_evidence == 'full')
    if desc["creative_evidence"] == "full":
        for entry in desc["reference_index"]:
            en = _norm_ref(entry)
            if ref_n in en or en in ref_n:
                return {"valid": True, "matched_in": "vlm_description", "creative_evidence": "full"}
        return {"valid": False, "reason": f"Reference '{reference}' not found in cached creative description for {ad_id}"}

    return {
        "valid": False,
        "reason": f"creative_evidence is 'limited' for {ad_id}; reference '{reference}' not in copy/CTA/segments",
    }
