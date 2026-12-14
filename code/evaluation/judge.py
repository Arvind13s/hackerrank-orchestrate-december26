"""Independent LLM-judge caller with separate-model support, SHA-256 disk caching, and usage tracking."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

CODE_ROOT = Path(__file__).resolve().parents[1]
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from config import CACHE_DIR, get_llm_settings  # noqa: E402
from usage_logger import log_usage  # noqa: E402

RUBRIC_PATH = CODE_ROOT / "prompts" / "judge_rubric.md"

_JUDGE_USAGE_LOCK = threading.Lock()
_JUDGE_USAGE: list[dict[str, Any]] = []


def get_judge_usage_records() -> list[dict[str, Any]]:
    with _JUDGE_USAGE_LOCK:
        return list(_JUDGE_USAGE)


def reset_judge_usage_records() -> None:
    with _JUDGE_USAGE_LOCK:
        _JUDGE_USAGE.clear()


def _record_judge_usage(
    case_id: str,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached: bool,
    check_kind: str,
) -> None:
    log_usage(case_id, provider, model, f"judge:{check_kind}", input_tokens, output_tokens, cached)
    with _JUDGE_USAGE_LOCK:
        _JUDGE_USAGE.append(
            {
                "case_id": case_id,
                "role": "judge",
                "check_kind": check_kind,
                "provider": provider,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cached": cached,
            }
        )


def _sha256(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def judge_model_info() -> dict[str, Any]:
    """Return configured judge model info and whether it differs from AGENT_MODEL."""
    j_cfg = get_llm_settings(role="judge")
    a_cfg = get_llm_settings(role="agent")
    return {
        "configured": bool(j_cfg["provider"] and j_cfg["model"] and j_cfg["api_key"]),
        "provider": j_cfg["provider"],
        "model": j_cfg["model"],
        "different_from_agent": bool(j_cfg["model"] and j_cfg["model"] != a_cfg["model"]),
    }


def call_judge_json(
    case_id: str,
    check_kind: str,
    payload: dict[str, Any],
    cache_dir: Path | None = None,
    timeout_s: float = 45.0,
    max_retries: int = 3,
    judge_caller: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run LLM-judge check with SHA-256 disk caching; returns {available, supported, issue, ...}."""
    rubric = RUBRIC_PATH.read_text(encoding="utf-8")
    if judge_caller is not None:
        raw = judge_caller(check_kind, payload)
        _record_judge_usage(case_id, "injected", "injected-judge", 0, 0, False, check_kind)
        return {"available": True, **raw}

    cfg = get_llm_settings(role="judge")
    provider, model, api_key, base_url = cfg["provider"], cfg["model"], cfg["api_key"], cfg["base_url"]
    if not provider or not model or not api_key:
        return {
            "available": False,
            "supported": None,
            "issue": "LLM-judge unavailable (JUDGE_MODEL/API key not configured in .env).",
        }

    prompt = (
        f"{rubric}\n\n"
        f"Task kind: {check_kind}\n"
        "Return ONLY valid JSON.\n"
        f"Input:\n{json.dumps(payload, ensure_ascii=False)}"
    )
    cdir = (cache_dir or CACHE_DIR) / "judge"
    cdir.mkdir(parents=True, exist_ok=True)
    key = _sha256({"provider": provider, "model": model, "prompt": prompt})
    cpath = cdir / f"{key}.json"
    if cpath.exists():
        cached = json.loads(cpath.read_text(encoding="utf-8"))
        _record_judge_usage(case_id, provider, model, 0, 0, True, check_kind)
        return {"available": True, **cached}

    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            if provider == "gemini":
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                body = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
                }
                resp = httpx.post(url, json=body, timeout=timeout_s)
                resp.raise_for_status()
                raw = resp.json()
                parts = raw["candidates"][0]["content"].get("parts") or []
                text = "\n".join(p["text"] for p in parts if "text" in p and not p.get("thought")).strip()
                usage = raw.get("usageMetadata", {})
                in_tok = int(usage.get("promptTokenCount", 0))
                out_tok = int(usage.get("candidatesTokenCount", 0))
            else:
                url = f"{base_url.rstrip('/')}/chat/completions"
                headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
                body = {
                    "model": model,
                    "temperature": 0.0,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "user", "content": prompt}],
                }
                resp = httpx.post(url, headers=headers, json=body, timeout=timeout_s)
                resp.raise_for_status()
                raw = resp.json()
                text = raw["choices"][0]["message"]["content"]
                usage = raw.get("usage", {})
                in_tok = int(usage.get("prompt_tokens", 0))
                out_tok = int(usage.get("completion_tokens", 0))

            parsed = json.loads(text)
            cpath.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
            _record_judge_usage(case_id, provider, model, in_tok, out_tok, False, check_kind)
            return {"available": True, **parsed}
        except Exception as exc:
            last_err = exc
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429 and (
                "PerDay" in exc.response.text or "GenerateRequestsPerDay" in exc.response.text
            ):
                break
            if attempt < max_retries - 1:
                time.sleep(2**attempt)
    return {"available": False, "supported": None, "issue": f"Judge call failed: {last_err}"}
