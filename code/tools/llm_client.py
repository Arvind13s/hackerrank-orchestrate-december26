"""Disk-cached LLM JSON helper with SHA-256 keying, timeouts, retries, and usage accounting."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from config import CACHE_DIR, get_llm_settings, model_problem
from usage_logger import (
    SpendCapExceeded,
    check_spend_cap,
    llm_call_slot,
    log_usage,
    mark_provider_exhausted,
)

_USAGE_LOCK = threading.Lock()
_USAGE_RECORDS: list[dict[str, Any]] = []


def get_usage_records() -> list[dict[str, Any]]:
    """Return a copy of recorded LLM usage events."""
    with _USAGE_LOCK:
        return list(_USAGE_RECORDS)


def reset_usage_records() -> None:
    """Clear in-memory LLM usage records."""
    with _USAGE_LOCK:
        _USAGE_RECORDS.clear()


def _record_usage(
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached: bool,
    role: str,
    cost_usd: float | None = None,
) -> None:
    log_usage("brief", provider, model, role, input_tokens, output_tokens, cached, cost_usd=cost_usd)
    with _USAGE_LOCK:
        _USAGE_RECORDS.append(
            {
                "role": role,
                "provider": provider,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cached": cached,
            }
        )


def sha256_cache_key(payload: dict[str, Any]) -> str:
    """Return deterministic SHA-256 hex digest for a JSON-serializable payload."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _error_detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or "")[:200]
        if isinstance(err, str):
            return err[:200]
    except Exception:  # noqa: BLE001
        pass
    return ""


def call_json_llm(
    prompt: str,
    role: str = "brief_parser",
    cache_dir: Path | None = None,
    timeout_s: float = 45.0,
    max_retries: int = 3,
) -> dict[str, Any]:
    """Call the configured model expecting a JSON object, cached by sha256(model+prompt).

    Retries only transport errors and 429/5xx. A 4xx (bad model id, bad key) raises
    immediately so a configuration mistake cannot silently burn through the batch.
    """
    cfg = get_llm_settings(role=role)
    provider = cfg["provider"]
    model = cfg["model"]
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    problem = model_problem(model, provider)
    if not provider or not api_key or problem:
        raise RuntimeError(
            f"LLM not usable for role {role!r}: {problem or 'missing provider or API key'}"
        )

    cdir = (cache_dir or CACHE_DIR) / "llm"
    cdir.mkdir(parents=True, exist_ok=True)
    key = sha256_cache_key({"provider": provider, "model": model, "prompt": prompt})
    cpath = cdir / f"{key}.json"
    if cpath.exists():
        cached_obj = json.loads(cpath.read_text(encoding="utf-8"))
        _record_usage(provider, model, 0, 0, True, role)
        return cached_obj

    check_spend_cap()
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            in_tok = out_tok = 0
            cost_usd: float | None = None
            if provider == "gemini":
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                body = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "responseMimeType": "application/json",
                        "temperature": 0.0,
                        "maxOutputTokens": 800,
                    },
                }
                with llm_call_slot():
                    resp = httpx.post(url, json=body, timeout=timeout_s)
            else:
                url = f"{base_url.rstrip('/')}/chat/completions"
                headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "X-Title": "HackerRank Orchestrate Dec 2026",
                }
                body = {
                    "model": model,
                    "temperature": 0.0,
                    "max_tokens": 800,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "user", "content": prompt}],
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
                detail = _error_detail(resp)
                if resp.status_code == 402:
                    # Usually a transient in-flight reservation clash; retry, then stop.
                    if attempt < max_retries - 1:
                        time.sleep(min(30.0, 5.0 * (attempt + 1)))
                        continue
                    mark_provider_exhausted(detail or "insufficient credits")
                    raise SpendCapExceeded(
                        f"{provider} cannot fund more calls: HTTP 402"
                        + (f" - {detail}" if detail else "")
                    )
                raise RuntimeError(
                    f"{provider} rejected model {model!r}: HTTP {resp.status_code}"
                    + (f" - {detail}" if detail else "")
                )

            if provider == "gemini":
                raw = resp.json()
                text = raw["candidates"][0]["content"]["parts"][0]["text"]
                usage = raw.get("usageMetadata", {})
                in_tok = int(usage.get("promptTokenCount", 0))
                out_tok = int(usage.get("candidatesTokenCount", 0))
            else:
                raw = resp.json()
                text = raw["choices"][0]["message"]["content"]
                usage = raw.get("usage") or {}
                in_tok = int(usage.get("prompt_tokens", 0))
                out_tok = int(usage.get("completion_tokens", 0))
                if usage.get("cost") is not None:
                    cost_usd = float(usage["cost"])

            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                raise ValueError("LLM JSON response must be an object")
            cpath.write_text(
                json.dumps(parsed, ensure_ascii=False, indent=2),
                encoding="utf-8",
                newline="\n",
            )
            _record_usage(provider, model, in_tok, out_tok, False, role, cost_usd=cost_usd)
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
    raise RuntimeError(f"LLM call failed after {max_retries} attempts: {last_err}")
