"""Bounded, auditable LLM tool-calling agent with circuit breaker, rate-limit backoff, and token caps."""
from __future__ import annotations

import hashlib
import json
import random
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

CODE_ROOT = Path(__file__).resolve().parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from allocator import propose_allocation, reconcile_decision_metrics  # noqa: E402
from config import CACHE_DIR, get_llm_settings, get_runtime_settings, is_llm_configured, llm_ready  # noqa: E402
from creative import describe as creative_describe  # noqa: E402
from creative import find_moment as creative_find_moment  # noqa: E402
from metrics import allocation_headroom, compute_case_metrics  # noqa: E402
from schemas import CampaignPlan, DecisionMetricItem, PrimaryMetric, ScopeRef, SecondaryMetric  # noqa: E402
from tools import (  # noqa: E402
    EvidenceLedger,
    ToolContext,
    analyze_comparisons,
    get_ab_tests,
    get_brief,
    get_deliveries,
    get_limits,
    get_outcomes,
    get_peers,
    get_request,
    get_secondary,
    get_video_segments,
    inspect_creative,
    list_ads,
    list_scopes,
)
from usage_logger import (  # noqa: E402
    SpendCapExceeded,
    check_spend_cap,
    llm_call_slot,
    log_usage,
    mark_provider_exhausted,
)

PROMPT_PATH = CODE_ROOT / "prompts" / "agent_system.md"
TRACES_DIR = CODE_ROOT / "traces"

_AGENT_USAGE_LOCK = threading.Lock()
_AGENT_USAGE: list[dict[str, Any]] = []


class AgentConfigError(RuntimeError):
    """Raised when the LLM provider/model/key configuration cannot work at all."""


class CircuitBreakerOpen(RuntimeError):
    """Raised when consecutive failures trip both primary and fallback models."""


class CircuitBreaker:
    """Thread-safe consecutive-failure circuit breaker with fallback model downgrade."""

    def __init__(self, threshold: int = 5, fallback_model: str = "") -> None:
        self.threshold = max(1, threshold)
        self.fallback_model = fallback_model.strip()
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._using_fallback = False
        self._open_degraded = False

    def current_model(self, primary_model: str) -> str:
        with self._lock:
            if self._open_degraded:
                raise CircuitBreakerOpen("Circuit breaker open; routing to degraded deterministic fallback.")
            if self._using_fallback and self.fallback_model:
                return self.fallback_model
            return primary_model

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0

    def record_failure(self) -> str:
        """Record one failure and return state: 'ok', 'switched_to_fallback', or 'opened_degraded'."""
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.threshold:
                if not self._using_fallback and self.fallback_model:
                    self._using_fallback = True
                    self._consecutive_failures = 0
                    return "switched_to_fallback"
                self._open_degraded = True
                return "opened_degraded"
            return "ok"

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "consecutive_failures": self._consecutive_failures,
                "using_fallback": self._using_fallback,
                "open_degraded": self._open_degraded,
                "fallback_model": self.fallback_model,
            }


_DEFAULT_BREAKER: CircuitBreaker | None = None


def get_default_breaker() -> CircuitBreaker:
    global _DEFAULT_BREAKER
    if _DEFAULT_BREAKER is None:
        rt = get_runtime_settings()
        _DEFAULT_BREAKER = CircuitBreaker(
            threshold=rt["circuit_breaker_threshold"],
            fallback_model=rt["fallback_model"],
        )
    return _DEFAULT_BREAKER


def get_agent_usage_records() -> list[dict[str, Any]]:
    """Return recorded agent LLM usage events."""
    with _AGENT_USAGE_LOCK:
        return list(_AGENT_USAGE)


def reset_agent_usage_records() -> None:
    """Reset recorded agent LLM usage events."""
    with _AGENT_USAGE_LOCK:
        _AGENT_USAGE.clear()


def _record_agent_usage(
    case_id: str,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached: bool,
    cost_usd: float | None = None,
) -> None:
    log_usage(case_id, provider, model, "agent", input_tokens, output_tokens, cached, cost_usd=cost_usd)
    with _AGENT_USAGE_LOCK:
        _AGENT_USAGE.append(
            {
                "case_id": case_id,
                "role": "agent",
                "provider": provider,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cached": cached,
                "cost_usd": 0.0 if cached else (round(float(cost_usd), 6) if cost_usd is not None else None),
            }
        )


TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_case_bundle",
            "description": "Retrieve compact batched evidence for case_id in one call: brief summary, scopes, campaign ads, pooled candidate metrics + headroom, A/B tests, and peer comparability.",
            "parameters": {
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "ad_unit_value_overrides": {
                        "type": "object",
                        "additionalProperties": {"type": "number"},
                    },
                },
                "required": ["case_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_request",
            "description": "Retrieve the marketing request details (question, as_of, budget, objective, secondary limit) for case_id.",
            "parameters": {"type": "object", "properties": {"case_id": {"type": "string"}}, "required": ["case_id"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_brief",
            "description": "Retrieve the structured campaign brief for campaign_id.",
            "parameters": {"type": "object", "properties": {"campaign_id": {"type": "string"}}, "required": ["campaign_id"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_scopes",
            "description": "List all scopes for case_id with eligibility, max_spend_usd, geo, language, audience, platform, and channel.",
            "parameters": {"type": "object", "properties": {"case_id": {"type": "string"}}, "required": ["case_id"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_ads",
            "description": "List campaign or peer ads (ad_copy, cta, media_paths) for a case_id or campaign_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "case_id_or_campaign_id": {"type": "string"},
                    "source": {"type": "string", "enum": ["campaign", "peer", "all"]},
                },
                "required": ["case_id_or_campaign_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_deliveries",
            "description": "Get delivery rows (spend, impressions, clicks, video_starts) for case_id strictly up to as_of.",
            "parameters": {
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "as_of": {"type": "string"},
                    "scope_id": {"type": "string"},
                    "ad_id": {"type": "string"},
                },
                "required": ["case_id", "as_of"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_outcomes",
            "description": "Get latest outcome/funnel reports per delivery_id up to as_of with confirmed/pending/partial_window/unavailable status.",
            "parameters": {
                "type": "object",
                "properties": {
                    "delivery_ids": {"type": "array", "items": {"type": "string"}},
                    "as_of": {"type": "string"},
                    "event": {"type": "string"},
                },
                "required": ["delivery_ids", "as_of"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_secondary",
            "description": "Get latest secondary metric reports per delivery_id up to as_of with numerator/denominator and status.",
            "parameters": {
                "type": "object",
                "properties": {
                    "delivery_ids": {"type": "array", "items": {"type": "string"}},
                    "as_of": {"type": "string"},
                    "metric": {"type": "string"},
                },
                "required": ["delivery_ids", "as_of"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_limits",
            "description": "Get scope caps and effective ad_limits (effective_on <= as_of and reported_on <= as_of) for case_id.",
            "parameters": {
                "type": "object",
                "properties": {"case_id": {"type": "string"}, "as_of": {"type": "string"}},
                "required": ["case_id", "as_of"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_ab_tests",
            "description": "Get completed A/B comparisons visible by as_of with arms, deliveries, changed_element, and held_fixed.",
            "parameters": {
                "type": "object",
                "properties": {"case_id": {"type": "string"}, "as_of": {"type": "string"}},
                "required": ["case_id", "as_of"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_video_segments",
            "description": "Get video segment metrics (mm:ss ranges, playbacks, CTA clicks) for delivery_id.",
            "parameters": {
                "type": "object",
                "properties": {"delivery_id": {"type": "string"}, "as_of": {"type": "string"}},
                "required": ["delivery_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_peers",
            "description": "Get peer ads, deliveries, outcomes, and metadata comparability status for case_id.",
            "parameters": {
                "type": "object",
                "properties": {"case_id": {"type": "string"}, "as_of": {"type": "string"}},
                "required": ["case_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compute_metrics",
            "description": "Compute pooled candidate metrics, primary/secondary statuses, and headroom for case_id. Pass ad_unit_value_overrides when net_value unit contributions are stated in question prose.",
            "parameters": {
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "ad_unit_value_overrides": {
                        "type": "object",
                        "additionalProperties": {"type": "number"},
                    },
                },
                "required": ["case_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "allocation_headroom",
            "description": "Compute max sensible spend = min(scope_cap, ad_cap, remaining_capacity in USD, remaining_budget).",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope_cap_usd": {"type": ["number", "null"]},
                    "ad_cap_usd": {"type": ["number", "null"]},
                    "remaining_capacity": {"type": ["integer", "null"]},
                    "observed_cost_per_outcome": {"type": ["number", "null"]},
                    "remaining_budget_usd": {"type": "number"},
                    "eligible": {"type": "boolean"},
                },
                "required": [
                    "scope_cap_usd",
                    "ad_cap_usd",
                    "remaining_capacity",
                    "observed_cost_per_outcome",
                    "remaining_budget_usd",
                ],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_creative",
            "description": "Inspect ad copy, CTA, VLM image/video descriptions, and segment retention/CTA spikes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ad_id": {"type": "string"},
                    "delivery_id": {"type": "string"},
                    "as_of": {"type": "string"},
                },
                "required": ["ad_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_creative_moment",
            "description": "Find timestamps in a video ad matching a visual/scene query (e.g. 'phone shot').",
            "parameters": {
                "type": "object",
                "properties": {
                    "ad_id": {"type": "string"},
                    "query": {"type": "string"},
                    "delivery_id": {"type": "string"},
                    "as_of": {"type": "string"},
                },
                "required": ["ad_id", "query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_allocation",
            "description": "Check draft allocations against budget, caps, eligibility, and secondary limits. Returns violations to fix.",
            "parameters": {
                "type": "object",
                "properties": {
                    "allocations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "ad_variant_id": {"type": "string"},
                                "scope": {
                                    "type": "object",
                                    "properties": {"scope_id": {"type": "string"}},
                                    "required": ["scope_id"],
                                },
                                "allocation_usd": {"type": "number"},
                            },
                            "required": ["ad_variant_id", "scope", "allocation_usd"],
                        },
                    },
                    "proposed_test_cost_usd": {"type": ["number", "null"]},
                },
                "required": ["allocations"],
            },
        },
    },
]


def _sha256_payload(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _strip_json_fences(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    return s


def _cap_tool_json(obj: Any, max_chars: int) -> str:
    """Serialize tool output compactly and cap size to avoid context bloat."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if len(raw) <= max_chars:
        return raw
    return json.dumps(
        {
            "truncated": True,
            "original_chars": len(raw),
            "max_chars": max_chars,
            "preview": raw[: max(200, max_chars - 120)],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _clean_gemini_schema(node: Any) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "additionalProperties":
                continue
            if k == "type" and isinstance(v, list):
                non_null = [x for x in v if x != "null"]
                out["type"] = non_null[0] if non_null else "string"
                out["nullable"] = True
            else:
                out[k] = _clean_gemini_schema(v)
        return out
    if isinstance(node, list):
        return [_clean_gemini_schema(x) for x in node]
    return node


def _to_gemini_tools(tools_spec: list[dict[str, Any]]) -> list[dict[str, Any]]:
    decls = []
    for t in tools_spec:
        fn = t["function"]
        params = _clean_gemini_schema(fn["parameters"])
        decls.append({"name": fn["name"], "description": fn["description"], "parameters": params})
    return [{"functionDeclarations": decls}]


def _openai_messages_to_gemini(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    sys_parts: list[str] = []
    contents: list[dict[str, Any]] = []
    id_to_name: dict[str, str] = {}

    for msg in messages:
        role = msg["role"]
        if role == "system":
            sys_parts.append(msg["content"])
        elif role == "user":
            contents.append({"role": "user", "parts": [{"text": msg["content"]}]})
        elif role == "assistant":
            parts: list[dict[str, Any]] = []
            if msg.get("content"):
                parts.append({"text": msg["content"]})
            for tc in msg.get("tool_calls", []):
                fn = tc["function"]
                id_to_name[tc["id"]] = fn["name"]
                args = json.loads(fn["arguments"]) if isinstance(fn["arguments"], str) else fn["arguments"]
                fc_part: dict[str, Any] = {"functionCall": {"name": fn["name"], "args": args}}
                if tc.get("thought_signature"):
                    fc_part["thoughtSignature"] = tc["thought_signature"]
                parts.append(fc_part)
            contents.append({"role": "model", "parts": parts})
        elif role == "tool":
            name = msg.get("name") or id_to_name.get(msg.get("tool_call_id", ""), "tool")
            resp_obj = json.loads(msg["content"]) if isinstance(msg["content"], str) else msg["content"]
            part = {"functionResponse": {"name": name, "response": {"result": resp_obj}}}
            if contents and contents[-1]["role"] == "user" and all("functionResponse" in p for p in contents[-1]["parts"]):
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})

    return "\n\n".join(sys_parts), contents


def _sleep_backoff(attempt: int, retry_after_header: str | None = None) -> None:
    if retry_after_header:
        try:
            delay = max(0.5, min(30.0, float(retry_after_header)))
            time.sleep(delay)
            return
        except ValueError:
            pass
    delay = min(16.0, (2**attempt) + random.uniform(0.1, 0.6))
    time.sleep(delay)


def _reasoning_payload(mode: str) -> dict[str, Any]:
    """Map LLM_REASONING to the OpenRouter `reasoning` parameter (off by default)."""
    m = (mode or "off").strip().lower()
    if m in {"off", "none", "disabled", "false", "0"}:
        return {"enabled": False}
    if m in {"on", "true", "1"}:
        return {"enabled": True}
    return {"effort": m}  # low | medium | high


def _http_error_detail(resp: httpx.Response) -> str:
    """Return a short, secret-free error message from a provider response."""
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            msg = str(err.get("message") or err.get("code") or "")[:200]
            return msg
        if isinstance(err, str):
            return err[:200]
    except Exception:  # noqa: BLE001
        pass
    return ""


def call_agent_turn(
    case_id: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    cache_dir: Path | None = None,
    timeout_s: float | None = None,
    max_retries: int | None = None,
    breaker: CircuitBreaker | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Call the configured model with retries, spend cap, circuit breaker, and disk caching.

    Retries only on 429/5xx and transport/timeout errors. A 4xx such as an invalid
    model id raises AgentConfigError immediately so the run fails fast instead of
    silently degrading all 500 cases.
    """
    status = llm_ready("agent")
    if not status["ready"]:
        raise AgentConfigError("LLM configuration is not usable: " + "; ".join(status["problems"]))

    cfg = get_llm_settings(role="agent")
    provider = cfg["provider"]
    primary_model = cfg["model"]
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    rt = get_runtime_settings()
    timeout_s = float(timeout_s if timeout_s is not None else rt["llm_timeout_s"])
    max_retries = max(1, int(max_retries if max_retries is not None else rt["llm_call_retries"]))
    temperature = float(rt["llm_temperature"])
    reasoning = _reasoning_payload(rt["llm_reasoning"]) if provider == "openrouter" else None

    cb = breaker or get_default_breaker()
    model = cb.current_model(primary_model)

    cdir = (cache_dir or CACHE_DIR) / "agent"
    cdir.mkdir(parents=True, exist_ok=True)
    key = _sha256_payload(
        {
            "provider": provider,
            "model": model,
            "messages": messages,
            "tools": tools,
            "temperature": temperature,
            "reasoning": reasoning,
            "max_tokens": max_tokens,
        }
    )
    cpath = cdir / f"{key}.json"
    if cpath.exists():
        cached = json.loads(cpath.read_text(encoding="utf-8"))
        _record_agent_usage(case_id, provider, model, 0, 0, True)
        return cached

    check_spend_cap()
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            model = cb.current_model(primary_model)
            in_tok = out_tok = 0
            cost_usd: float | None = None
            if provider == "gemini":
                sys_text, contents = _openai_messages_to_gemini(messages)
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                gen_cfg: dict[str, Any] = {"temperature": temperature}
                if max_tokens:
                    gen_cfg["maxOutputTokens"] = int(max_tokens)
                body: dict[str, Any] = {
                    "systemInstruction": {"parts": [{"text": sys_text}]},
                    "contents": contents,
                    "generationConfig": gen_cfg,
                }
                if tools:
                    body["tools"] = _to_gemini_tools(tools)
                with llm_call_slot():
                    resp = httpx.post(url, json=body, timeout=timeout_s)
                if resp.status_code == 429 or resp.status_code >= 500:
                    detail = _http_error_detail(resp)
                    last_err = RuntimeError(f"HTTP {resp.status_code}{(': ' + detail) if detail else ''}")
                    if resp.status_code == 429 and ("PerDay" in resp.text or "GenerateRequestsPerDay" in resp.text):
                        mark_provider_exhausted(detail or f"Gemini daily quota exhausted for {model}")
                        raise SpendCapExceeded(f"Gemini daily quota exhausted for {model}: {detail}")
                    if cb.record_failure() == "opened_degraded":
                        raise CircuitBreakerOpen(f"Circuit breaker opened after HTTP {resp.status_code}")
                    _sleep_backoff(attempt, resp.headers.get("Retry-After"))
                    continue
                if resp.status_code >= 400:
                    raise AgentConfigError(
                        f"Gemini rejected model {model!r}: HTTP {resp.status_code} {_http_error_detail(resp)}".strip()
                    )
                raw = resp.json()
                parts = raw["candidates"][0]["content"].get("parts") or []
                text_parts = [p["text"] for p in parts if "text" in p and not p.get("thought")]
                tool_calls = []
                for idx, p in enumerate(parts):
                    if "functionCall" in p:
                        fc = p["functionCall"]
                        tc_obj: dict[str, Any] = {
                            "id": f"call_{idx}_{fc['name']}",
                            "type": "function",
                            "function": {
                                "name": fc["name"],
                                "arguments": json.dumps(fc.get("args", {}), ensure_ascii=False),
                            },
                        }
                        if p.get("thoughtSignature"):
                            tc_obj["thought_signature"] = p["thoughtSignature"]
                        tool_calls.append(tc_obj)
                usage = raw.get("usageMetadata", {})
                in_tok = int(usage.get("promptTokenCount", 0))
                out_tok = int(usage.get("candidatesTokenCount", 0))
                result = {
                    "content": "\n".join(text_parts).strip(),
                    "tool_calls": tool_calls,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "model_used": model,
                }
            else:
                url = f"{base_url.rstrip('/')}/chat/completions"
                headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "X-Title": "HackerRank Orchestrate Dec 2026",
                }
                # Stable static system message first for provider prefix prompt caching;
                # attach Anthropic cache_control metadata when targeting Anthropic-compatible endpoints.
                msg_payload = messages
                if provider == "anthropic" and messages and messages[0]["role"] == "system":
                    msg_payload = [
                        {
                            "role": "system",
                            "content": [
                                {
                                    "type": "text",
                                    "text": messages[0]["content"],
                                    "cache_control": {"type": "ephemeral"},
                                }
                            ],
                        },
                        *messages[1:],
                    ]
                body = {"model": model, "temperature": temperature, "messages": msg_payload}
                if tools:
                    body["tools"] = tools
                    body["tool_choice"] = "auto"
                if reasoning is not None:
                    body["reasoning"] = reasoning
                if max_tokens:
                    body["max_tokens"] = int(max_tokens)
                if provider == "openrouter":
                    body["usage"] = {"include": True}
                with llm_call_slot():
                    resp = httpx.post(url, headers=headers, json=body, timeout=timeout_s)
                if resp.status_code == 429 or resp.status_code >= 500:
                    last_err = RuntimeError(f"HTTP {resp.status_code}")
                    if cb.record_failure() == "opened_degraded":
                        raise CircuitBreakerOpen(f"Circuit breaker opened after HTTP {resp.status_code}")
                    _sleep_backoff(attempt, resp.headers.get("Retry-After"))
                    continue
                if resp.status_code >= 400:
                    detail = _http_error_detail(resp)
                    if resp.status_code == 402:
                        # OpenRouter returns 402 when in-flight reservations exceed the
                        # available balance; it usually clears once those settle.
                        if attempt < max_retries - 1:
                            time.sleep(min(30.0, 5.0 * (attempt + 1)))
                            continue
                        mark_provider_exhausted(detail or "insufficient credits")
                        raise SpendCapExceeded(
                            f"{provider} cannot fund more calls: HTTP 402"
                            + (f" - {detail}" if detail else "")
                        )
                    raise AgentConfigError(
                        f"{provider} rejected model {model!r}: HTTP {resp.status_code}{(' - ' + detail) if detail else ''}"
                    )
                raw = resp.json()
                msg = raw["choices"][0]["message"]
                usage = raw.get("usage") or {}
                in_tok = int(usage.get("prompt_tokens", 0) or 0)
                out_tok = int(usage.get("completion_tokens", 0) or 0)
                if usage.get("cost") is not None:
                    cost_usd = float(usage["cost"])
                result = {
                    "content": (msg.get("content") or "").strip(),
                    "tool_calls": msg.get("tool_calls") or [],
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "model_used": model,
                }

            cb.record_success()
            cpath.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
            _record_agent_usage(case_id, provider, model, in_tok, out_tok, False, cost_usd=cost_usd)
            return result
        except CircuitBreakerOpen:
            raise
        except AgentConfigError:
            raise
        except SpendCapExceeded:
            raise
        except (httpx.TimeoutException, httpx.TransportError, json.JSONDecodeError) as exc:
            last_err = exc
            if cb.record_failure() == "opened_degraded":
                raise CircuitBreakerOpen(f"Circuit breaker opened after transport failures: {exc}") from exc
            if attempt < max_retries - 1:
                _sleep_backoff(attempt)
        except Exception as exc:  # noqa: BLE001 - unexpected provider payload shape
            last_err = exc
            if cb.record_failure() == "opened_degraded":
                raise CircuitBreakerOpen(f"Circuit breaker opened after provider error: {exc}") from exc
            if attempt < max_retries - 1:
                _sleep_backoff(attempt)
    raise RuntimeError(f"Agent LLM call failed after {max_retries} attempts: {last_err}")



def _build_degraded_plan(
    case_id: str,
    best_raw: dict[str, Any] | None,
    computed_metrics: dict[str, Any],
    scopes: list[dict[str, Any]],
    brief: dict[str, Any] | None,
    ctx: ToolContext,
    reason_note: str = "Degraded fallback plan after schema/constraint retry exhaustion.",
) -> CampaignPlan:
    """Construct a schema-valid best-so-far deterministic plan when retries/breaker trip."""
    raw = dict(best_raw or {})
    budget_usd = float(computed_metrics["request"]["budget_usd"])

    valid_allocs: list[dict[str, Any]] = []
    for a in raw.get("allocations_json", []) if isinstance(raw.get("allocations_json"), list) else []:
        if isinstance(a, dict) and a.get("ad_variant_id") and isinstance(a.get("scope"), dict) and a["scope"].get("scope_id"):
            chk = propose_allocation([*valid_allocs, a], computed_metrics, scopes, brief=brief)
            if chk["valid"]:
                valid_allocs.append(a)

    unalloc = round(max(0.0, budget_usd - sum(float(a["allocation_usd"]) for a in valid_allocs)), 2)

    dms: list[DecisionMetricItem] = []
    for c in computed_metrics["candidates"]:
        cp, cs = c["primary"], c["secondary"]
        dms.append(
            DecisionMetricItem(
                ad_variant_id=c["ad_variant_id"],
                scope=ScopeRef(scope_id=c["scope"]["scope_id"]),
                spend_usd=c["spend_usd"],
                qualifying_outcomes=c["qualifying_outcomes"],
                primary=PrimaryMetric(**cp),
                secondary=SecondaryMetric(
                    name=cs["name"],
                    value=cs["value"],
                    unit=cs["unit"],
                    status=cs["status"],
                    operator=cs["operator"],
                    limit=cs["limit"],
                    meets_limit=cs["meets_limit"],
                    numerator=cs["numerator"],
                    denominator=cs["denominator"],
                ),
            )
        )

    ledger_ids = sorted(ctx.ledger.source_ids())
    refs = raw.get("evidence_refs_json")
    if not isinstance(refs, list) or not refs:
        refs = [{"source_id": sid, "detail": "Retrieved evidence record"} for sid in ledger_ids[:10]]
    else:
        refs = [r for r in refs if isinstance(r, dict) and r.get("source_id") in ctx.ledger.source_ids() and r.get("detail")]

    extras = {
        "creative_recommendations_json": raw.get("creative_recommendations_json") if isinstance(raw.get("creative_recommendations_json"), list) else [],
        "comparisons_json": raw.get("comparisons_json") if isinstance(raw.get("comparisons_json"), list) else [],
    }
    base = dict(
        case_id=case_id,
        allocations_json=valid_allocs,
        unallocated_budget_usd=unalloc,
        decision_metrics_json=dms,
        evidence_refs_json=refs,
        rationale=str(raw.get("rationale") or reason_note),
    )
    try:
        return CampaignPlan(**base, **extras)
    except Exception:
        # Never let a malformed raw creative/comparison item break the degraded plan.
        return CampaignPlan(**base, creative_recommendations_json=[], comparisons_json=[])


def _compact_case_bundle(
    case_id: str,
    req: dict[str, Any],
    ctx: ToolContext,
    overrides: dict[str, float] | None,
) -> dict[str, Any]:
    """Batch brief, scopes, ads, pooled metrics, A/B tests, and peers into one compact payload."""
    brief = get_brief(req["campaign_id"], ctx=ctx)
    scopes_res = list_scopes(case_id, ctx=ctx)
    ads_res = list_ads(case_id, source="campaign", ctx=ctx)
    cm = compute_case_metrics(case_id, ctx=ctx, ad_unit_value_overrides=overrides)
    ab_res = get_ab_tests(case_id, req["as_of"], ctx=ctx)
    peers_res = get_peers(case_id, as_of=req["as_of"], ctx=ctx)

    compact_cands = [
        {
            "ad": c["ad_variant_id"],
            "scope": c["scope"]["scope_id"],
            "elig": c["scope_eligible"],
            "spend": c["spend_usd"],
            "q": c["qualifying_outcomes"],
            "pri": c["primary"],
            "sec": c["secondary"],
            "max_spend": c["headroom"]["max_sensible_spend_usd"],
            "bookable": c["bookable"],
            "dels": c["delivery_ids"],
            "src": c["source_ids"],
        }
        for c in cm["candidates"]
    ]
    compact_scopes = [
        {
            "id": s["scope_id"],
            "reg": s["region"],
            "lang": s["language"],
            "aud": s["audience"],
            "ch": s["channel"],
            "elig": s["eligible"],
            "cap": s["max_spend_usd"],
        }
        for s in scopes_res["scopes"]
    ]
    compact_ads = [
        {
            "id": a["ad_id"],
            "cta": a["cta"],
            "copy": a["ad_copy"],
            "media": a["media_paths"],
        }
        for a in ads_res["ads"]
    ]
    compact_peers = [
        {
            "ad": p["ad_id"],
            "brand": p["brand"],
            "del": p["delivery"]["delivery_id"],
            "comparable": p["comparability_status"],
            "reasons": p["incomparability_reasons"],
            "copy": p["ad_copy"],
        }
        for p in peers_res["peers"]
    ]
    return {
        "brief": {
            "source_id": brief["source_id"],
            "title": brief["title"],
            "testing_allowance": brief["testing_allowance"],
            "decision_deadline": brief["decision_deadline"],
        },
        "scopes": compact_scopes,
        "ads": compact_ads,
        "candidates": compact_cands,
        "ab_tests": ab_res["comparisons"],
        "peers": compact_peers,
        "_full_metrics": cm,
        "_full_scopes": scopes_res["scopes"],
        "_full_brief": brief,
    }


def _llm_configured() -> bool:
    """Check whether a provider, a valid model slug, and an API key are all available."""
    return is_llm_configured(role="agent")


def _build_deterministic_plan(
    case_id: str,
    ctx: ToolContext,
    req: dict[str, Any],
    brief: dict[str, Any],
    scopes_res: dict[str, Any],
    ads_res: dict[str, Any],
    deliveries_res: dict[str, Any],
    outcomes_res: dict[str, Any],
    secondary_res: dict[str, Any],
    limits_res: dict[str, Any],
    ab_tests_res: dict[str, Any],
    video_segments_by_delivery: dict[str, list[dict[str, Any]]],
    peers_res: dict[str, Any],
    ad_unit_overrides: dict[str, float],
) -> CampaignPlan:
    """Build a complete CampaignPlan without any LLM calls (deterministic fallback).

    Used when no API key is configured. Computes metrics, allocates greedily by
    objective within caps, builds creative recommendations via rule-based
    inspection, builds comparisons from completed A/B tests or a concrete
    proposal, and validates everything through propose_allocation.
    """
    as_of = req["as_of"]
    budget = req["budget_usd"]
    objective = req["objective"]
    ledger = ctx.ledger

    # Compute deterministic metrics
    case_metrics = compute_case_metrics(
        case_id, ctx=ctx, ad_unit_value_overrides=ad_unit_overrides or None
    )
    candidates = case_metrics["candidates"]

    # Filter bookable candidates and allocate greedily by objective
    bookable = [cand for cand in candidates if cand.get("bookable")]

    def _sort_key(c: dict[str, Any]):
        if objective == "cost_per_outcome":
            v = c.get("primary", {}).get("value")
            return (v is None, v if v is not None else float("inf"))
        if objective == "max_confirmed_outcomes":
            v = c.get("qualifying_outcomes")
            return (v is None, -(v if v is not None else 0))
        if objective == "net_value":
            v = c.get("primary", {}).get("value")
            spend = c.get("spend_usd", 0) or 0
            # Sort by net value per dollar spent (efficiency), not total net value,
            # matching the question's "net contribution per dollar of observed ad spend"
            efficiency = (float(v) / spend) if (v is not None and spend > 0) else float("-inf")
            return (v is None, -efficiency)
        return (False, 0)

    sorted_cands = sorted(bookable, key=_sort_key)
    allocations: list[dict[str, Any]] = []
    remaining = budget
    scope_totals: dict[str, float] = {}
    scope_cap_map = {s["scope_id"]: s.get("max_spend_usd") for s in scopes_res["scopes"]}
    for cand in sorted_cands:
        sid = cand["scope"]["scope_id"]
        headroom = cand.get("headroom", {}).get("max_sensible_spend_usd", 0) or 0
        if headroom <= 0:
            continue
        # Respect scope-level cap across all ads in the same scope
        scope_cap = scope_cap_map.get(sid)
        scope_used = scope_totals.get(sid, 0.0)
        scope_remaining = (budget - scope_used) if scope_cap is None else max(0.0, float(scope_cap) - scope_used)
        amount = round(min(headroom, scope_remaining, remaining), 2)
        if amount <= 0:
            continue
        allocations.append(
            {
                "ad_variant_id": cand["ad_variant_id"],
                "scope": {"scope_id": sid},
                "allocation_usd": amount,
            }
        )
        scope_totals[sid] = round(scope_used + amount, 2)
        remaining = round(remaining - amount, 2)

    # Validate allocations via propose_allocation
    alloc_chk = propose_allocation(
        allocations,
        case_metrics,
        scopes_res["scopes"],
        brief=brief,
    )
    if not alloc_chk["valid"]:
        allocations = []
        remaining = budget

    unallocated = round(max(0.0, budget - round(sum(float(a["allocation_usd"]) for a in allocations), 2)), 2)

    # Build decision_metrics from computed metrics (all candidates)
    dms: list[DecisionMetricItem] = []
    for cand in candidates:
        cp, cs = cand["primary"], cand["secondary"]
        dms.append(
            DecisionMetricItem(
                ad_variant_id=cand["ad_variant_id"],
                scope=ScopeRef(scope_id=cand["scope"]["scope_id"]),
                spend_usd=cand["spend_usd"],
                qualifying_outcomes=cand["qualifying_outcomes"],
                primary=PrimaryMetric(**cp),
                secondary=SecondaryMetric(
                    name=cs["name"],
                    value=cs["value"],
                    unit=cs["unit"],
                    status=cs["status"],
                    operator=cs["operator"],
                    limit=cs["limit"],
                    meets_limit=cs["meets_limit"],
                    numerator=cs["numerator"],
                    denominator=cs["denominator"],
                ),
            )
        )

    # Creative recommendations via rule-based inspection for funded ads
    funded_ad_ids = {a["ad_variant_id"] for a in allocations}
    creative_recs: list[dict[str, Any]] = []
    ads_to_inspect = [a for a in ads_res["ads"] if a["ad_id"] in funded_ad_ids] or ads_res["ads"][:3]

    for ad in ads_to_inspect:
        ad_del_ids = [d["delivery_id"] for d in deliveries_res["deliveries"] if d["ad_id"] == ad["ad_id"]]
        vsegs: list[dict[str, Any]] = []
        for did in ad_del_ids:
            vsegs.extend(video_segments_by_delivery.get(did, []))
        result = inspect_creative(ad, vsegs, req, brief, ctx=ctx, allow_llm=False)
        creative_recs.extend(result["recommendations"])

    # A/B comparisons: analyze completed tests or propose next test
    comp_result = analyze_comparisons(
        ab_tests_res, case_metrics, req, brief, ctx=ctx, available_for_test_usd=unallocated
    )
    comparisons = comp_result["comparisons"]

    # Build evidence refs from ledger + key sources
    extra_refs = [
        {"source_id": case_id, "detail": f"Request budget ${budget}, cutoff {as_of}"},
        {
            "source_id": req["campaign_id"],
            "detail": f"Campaign brief: {brief.get('goal', '')}",
        },
    ]
    seen_ref_ids: set[str] = set()
    evidence_refs: list[dict[str, str]] = []
    for ref in extra_refs:
        sid = ref.get("source_id", "")
        if sid and sid not in seen_ref_ids:
            evidence_refs.append(ref)
            seen_ref_ids.add(sid)
    for sid in sorted(ledger.source_ids()):
        if sid not in seen_ref_ids:
            evidence_refs.append({"source_id": sid, "detail": f"Retrieved via {sid}"})
            seen_ref_ids.add(sid)

    # Deterministic rationale
    alloc_summary = "; ".join(
        f"{a['ad_variant_id']} in {a['scope']['scope_id']}: ${a['allocation_usd']}" for a in allocations
    ) or "no allocations"
    parts = [
        f"Funded {alloc_summary}. ",
        f"Unallocated budget: ${unallocated}. ",
        f"Objective: {objective}. ",
    ]
    best = None
    for dm in dms:
        aid = dm.ad_variant_id
        sid = dm.scope.scope_id
        if any(a["ad_variant_id"] == aid and a["scope"]["scope_id"] == sid for a in allocations):
            p = dm.primary
            if p.value is not None and p.status == "confirmed":
                if best is None or (
                    objective == "cost_per_outcome" and p.value < best["value"]
                ) or (objective != "cost_per_outcome" and p.value > best["value"]):
                    best = {"ad": aid, "scope": sid, "value": p.value, "name": p.name}
    if best:
        parts.append(f"Best funded: {best['ad']} in {best['scope']} at ${best['value']} per {best['name']}. ")
    sec_summary: list[str] = []
    for dm in dms:
        sec = dm.secondary
        if sec.meets_limit is True:
            sec_summary.append(
                f"{dm.ad_variant_id}/{dm.scope.scope_id}: {sec.name} {sec.value}% {sec.operator} {sec.limit}% (pass)"
            )
        elif sec.meets_limit is False:
            sec_summary.append(
                f"{dm.ad_variant_id}/{dm.scope.scope_id}: {sec.name} {sec.value}% {sec.operator} {sec.limit}% (FAIL)"
            )
    if sec_summary:
        parts.append("Secondary limits: " + "; ".join(sec_summary) + ". ")
    if creative_recs:
        parts.append(f"Creative recommendations: {len(creative_recs)} proposed edits. ")
    if comparisons:
        parts.append(f"A/B comparisons: {len(comparisons)} reviewed. ")
    parts.append(
        "All allocations respect eligibility, scope caps, ad spend limits, "
        "and secondary metric protection as of the decision cutoff."
    )
    rationale = " ".join(parts)

    return CampaignPlan(
        case_id=case_id,
        allocations_json=allocations,
        unallocated_budget_usd=unallocated,
        decision_metrics_json=dms,
        creative_recommendations_json=creative_recs,
        comparisons_json=comparisons,
        evidence_refs_json=evidence_refs,
        rationale=rationale,
    )


def _extract_ad_unit_overrides(req: dict[str, Any]) -> dict[str, float]:
    """Extract per-ad signed contribution overrides from request prose for net_value cases."""
    overrides: dict[str, float] = {}
    if req.get("objective") != "net_value":
        return overrides
    import re as _re

    contrib_re = _re.compile(
        r"\$(\d+(?:\.\d+)?)\s+per\s+qualifying\s+unit\s+for\s+(ad_\d+)"
        r"(?:\s+and\s+\$(\d+(?:\.\d+)?)\s+for\s+(ad_\d+))?"
    )
    for m in contrib_re.finditer(req.get("question", "")):
        overrides[m.group(2)] = float(m.group(1))
        if m.group(3) is not None:
            overrides[m.group(4)] = float(m.group(3))
    return overrides


def run_case(
    case_id: str,
    ctx: ToolContext | None = None,
    llm_turn_caller: Callable[[list[dict[str, Any]], list[dict[str, Any]], int], dict[str, Any]] | None = None,
    vlm_caller: Callable[[str, list[Path]], dict[str, Any]] | None = None,
    breaker: CircuitBreaker | None = None,
    max_turns: int | None = None,
    max_tokens_per_case: int | None = None,
    max_validation_retries: int = 1,
    case_timeout_s: float | None = None,
    max_tool_result_chars: int | None = None,
    cache_dir: Path | None = None,
    trace_dir: Path | None = None,
    verbose: bool = False,
    force_deterministic: bool = False,
) -> dict[str, Any]:
    """Run the bounded tool-calling agent for one case_id and emit trace + validated CampaignPlan."""
    rt = get_runtime_settings()
    max_turns = max_turns if max_turns is not None else rt["llm_max_turns"]
    tok_cap = max_tokens_per_case if max_tokens_per_case is not None else rt["max_tokens_per_case"]
    timeout_limit = case_timeout_s if case_timeout_s is not None else rt["case_timeout_s"]
    tool_char_cap = max_tool_result_chars if max_tool_result_chars is not None else rt["max_tool_result_chars"]

    owns_ctx = ctx is None
    c = ctx or ToolContext(ledger=EvidenceLedger(case_id=case_id))
    tdir = trace_dir or TRACES_DIR
    tdir.mkdir(parents=True, exist_ok=True)
    trace_path = tdir / f"{case_id}.jsonl"
    trace_events: list[dict[str, Any]] = []
    started_at = time.monotonic()

    def log_event(ev_type: str, payload: dict[str, Any]) -> None:
        rec = {"case_id": case_id, "event": ev_type, **payload}
        trace_events.append(rec)
        if verbose:
            print(f"[{case_id}] {ev_type}: {json.dumps(payload, ensure_ascii=False)[:220]}")

    system_prompt = PROMPT_PATH.read_text(encoding="utf-8")
    req = get_request(case_id, ctx=c)
    state: dict[str, Any] = {
        "ad_unit_value_overrides": {},
        "computed_metrics": None,
        "scopes": None,
        "brief": None,
    }

    def exec_tool(name: str, args: dict[str, Any]) -> Any:
        if name == "get_case_bundle":
            overrides = args.get("ad_unit_value_overrides") or {}
            if overrides:
                state["ad_unit_value_overrides"].update({k: float(v) for k, v in overrides.items()})
            bundle = _compact_case_bundle(
                args["case_id"],
                req,
                c,
                state["ad_unit_value_overrides"] or None,
            )
            state["computed_metrics"] = bundle.pop("_full_metrics")
            state["scopes"] = bundle.pop("_full_scopes")
            state["brief"] = bundle.pop("_full_brief")
            return bundle
        if name == "get_request":
            return get_request(args["case_id"], ctx=c)
        if name == "get_brief":
            res = get_brief(args["campaign_id"], ctx=c)
            state["brief"] = res
            return res
        if name == "list_scopes":
            res = list_scopes(args["case_id"], ctx=c)
            state["scopes"] = res["scopes"]
            return res
        if name == "list_ads":
            return list_ads(args["case_id_or_campaign_id"], source=args.get("source", "campaign"), ctx=c)
        if name == "get_deliveries":
            return get_deliveries(
                args["case_id"],
                args["as_of"],
                scope_id=args.get("scope_id"),
                ad_id=args.get("ad_id"),
                ctx=c,
            )
        if name == "get_outcomes":
            return get_outcomes(args["delivery_ids"], args["as_of"], event=args.get("event"), ctx=c)
        if name == "get_secondary":
            return get_secondary(args["delivery_ids"], args["as_of"], metric=args.get("metric"), ctx=c)
        if name == "get_limits":
            return get_limits(args["case_id"], args["as_of"], ctx=c)
        if name == "get_ab_tests":
            return get_ab_tests(args["case_id"], args["as_of"], ctx=c)
        if name == "get_video_segments":
            return get_video_segments(args["delivery_id"], as_of=args.get("as_of"), ctx=c)
        if name == "get_peers":
            return get_peers(args["case_id"], as_of=args.get("as_of"), ctx=c)
        if name == "compute_metrics":
            overrides = args.get("ad_unit_value_overrides") or {}
            if overrides:
                state["ad_unit_value_overrides"].update({k: float(v) for k, v in overrides.items()})
            res = compute_case_metrics(
                args["case_id"],
                ctx=c,
                ad_unit_value_overrides=state["ad_unit_value_overrides"] or None,
            )
            state["computed_metrics"] = res
            return res
        if name == "allocation_headroom":
            return allocation_headroom(
                scope_cap_usd=args.get("scope_cap_usd"),
                ad_cap_usd=args.get("ad_cap_usd"),
                remaining_capacity=args.get("remaining_capacity"),
                observed_cost_per_outcome=args.get("observed_cost_per_outcome"),
                remaining_budget_usd=float(args["remaining_budget_usd"]),
                eligible=bool(args.get("eligible", True)),
            )
        if name == "describe_creative":
            return creative_describe(
                args["ad_id"],
                delivery_id=args.get("delivery_id"),
                as_of=args.get("as_of") or req["as_of"],
                ctx=c,
                vlm_caller=vlm_caller,
                cache_dir=cache_dir,
            )
        if name == "find_creative_moment":
            return creative_find_moment(
                args["ad_id"],
                args["query"],
                delivery_id=args.get("delivery_id"),
                as_of=args.get("as_of") or req["as_of"],
                ctx=c,
                vlm_caller=vlm_caller,
                cache_dir=cache_dir,
            )
        if name == "propose_allocation":
            if state["scopes"] is None:
                state["scopes"] = list_scopes(case_id, ctx=c)["scopes"]
            if state["computed_metrics"] is None:
                state["computed_metrics"] = compute_case_metrics(
                    case_id,
                    ctx=c,
                    ad_unit_value_overrides=state["ad_unit_value_overrides"] or None,
                )
            return propose_allocation(
                allocations=args["allocations"],
                computed_metrics=state["computed_metrics"],
                scopes=state["scopes"],
                brief=state["brief"],
                proposed_test_cost_usd=args.get("proposed_test_cost_usd"),
            )
        raise ValueError(f"Unknown tool: {name}")

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                f"Solve marketing request `{case_id}` (campaign `{req['campaign_id']}`, "
                f"as_of `{req['as_of']}`, budget `${req['budget_usd']}`). "
                f"Question: {req['question']}\n"
                "Tip: use `get_case_bundle` for compact batched evidence, verify draft allocations with `propose_allocation`, "
                "and output ONLY the final JSON object."
            ),
        },
    ]
    log_event("start", {"campaign_id": req["campaign_id"], "as_of": req["as_of"], "budget_usd": req["budget_usd"]})

    # Deterministic fallback when no usable LLM is configured (or when forced by the
    # caller, e.g. after the spend cap is reached): gather all evidence, build a plan
    # without any LLM calls, validate, and return.
    if (force_deterministic or not _llm_configured()) and llm_turn_caller is None:
        reason = (
            "Forced deterministic mode (spend cap or --deterministic)"
            if force_deterministic
            else "No usable LLM configuration (placeholder/invalid model or missing key)"
        )
        log_event("deterministic_fallback", {"reason": reason})
        scopes_res = list_scopes(case_id, ctx=c)
        log_event("tool_result", {"tool": "list_scopes", "ok": True, "args": {"case_id": case_id}})
        ads_res = list_ads(case_id, source="campaign", ctx=c)
        log_event("tool_result", {"tool": "list_ads", "ok": True, "args": {"case_id_or_campaign_id": case_id, "source": "campaign"}})
        as_of = req["as_of"]
        objective = req["objective"]
        deliveries_res = get_deliveries(case_id, as_of, ctx=c)
        log_event("tool_result", {"tool": "get_deliveries", "ok": True, "args": {"case_id": case_id, "as_of": as_of}})
        delivery_ids = [d["delivery_id"] for d in deliveries_res["deliveries"]]
        outcomes_res = get_outcomes(delivery_ids, as_of, event=req["success_event"], ctx=c)
        log_event("tool_result", {"tool": "get_outcomes", "ok": True, "args": {"delivery_ids": delivery_ids, "as_of": as_of, "event": req["success_event"]}})
        secondary_res = get_secondary(delivery_ids, as_of, metric=req["secondary_metric"], ctx=c)
        log_event("tool_result", {"tool": "get_secondary", "ok": True, "args": {"delivery_ids": delivery_ids, "as_of": as_of, "metric": req["secondary_metric"]}})
        limits_res = get_limits(case_id, as_of, ctx=c)
        log_event("tool_result", {"tool": "get_limits", "ok": True, "args": {"case_id": case_id, "as_of": as_of}})
        ab_tests_res = get_ab_tests(case_id, as_of, ctx=c)
        log_event("tool_result", {"tool": "get_ab_tests", "ok": True, "args": {"case_id": case_id, "as_of": as_of}})
        video_segments_by_delivery: dict[str, list[dict[str, Any]]] = {}
        for did in delivery_ids:
            vseg = get_video_segments(did, as_of=as_of, ctx=c)
            log_event("tool_result", {"tool": "get_video_segments", "ok": True, "args": {"delivery_id": did, "as_of": as_of}})
            if vseg["segments"]:
                video_segments_by_delivery[did] = vseg["segments"]
        peers_res = get_peers(case_id, as_of=as_of, ctx=c)
        log_event("tool_result", {"tool": "get_peers", "ok": True, "args": {"case_id": case_id, "as_of": as_of}})
        brief = state["brief"] or get_brief(req["campaign_id"], ctx=c)
        log_event("tool_result", {"tool": "get_brief", "ok": True, "args": {"campaign_id": req["campaign_id"]}})

        ad_unit_overrides = _extract_ad_unit_overrides(req)

        det_plan = _build_deterministic_plan(
            case_id, c, req, brief, scopes_res, ads_res, deliveries_res,
            outcomes_res, secondary_res, limits_res, ab_tests_res,
            video_segments_by_delivery, peers_res, ad_unit_overrides,
        )
        cm_for_recon = compute_case_metrics(
            case_id, ctx=c, ad_unit_value_overrides=ad_unit_overrides or None
        )
        final_plan, corrections = reconcile_decision_metrics(det_plan, cm_for_recon)
        log_event(
            "complete",
            {
                "degraded": False,
                "tool_turns": 0,
                "corrections_count": len(corrections),
                "total_input_tokens": 0,
                "total_output_tokens": 0,
                "ledger_source_ids_count": len(c.ledger.source_ids()),
                "final_plan": final_plan.model_dump(),
                "deterministic_fallback": True,
            },
        )
        trace_path.write_text(
            "\n".join(json.dumps(ev, ensure_ascii=False) for ev in trace_events) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return {
            "case_id": case_id,
            "plan": final_plan,
            "degraded": False,
            "corrections": corrections,
            "tool_turns": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "trace_path": str(trace_path),
            "ledger": c.ledger.to_dict(),
        }

    total_in_tok = 0
    total_out_tok = 0
    final_text = ""
    tool_turns = 0
    breaker_degraded_reason: str | None = None

    try:
        for turn in range(max_turns):
            if (time.monotonic() - started_at) > timeout_limit:
                breaker_degraded_reason = f"case_timeout_exceeded ({timeout_limit}s)"
                break

            active_tools = TOOLS_SPEC if turn < max_turns - 1 and (total_in_tok + total_out_tok) < tok_cap else []
            if not active_tools and turn > 0:
                messages.append(
                    {"role": "user", "content": "Tool turn/token cap reached. Output ONLY the final validated JSON plan now."}
                )

            try:
                if llm_turn_caller is not None:
                    resp = llm_turn_caller(messages, active_tools, turn)
                else:
                    resp = call_agent_turn(
                        case_id,
                        messages,
                        active_tools,
                        cache_dir=cache_dir,
                        breaker=breaker,
                        max_tokens=rt["llm_max_output_tokens"],
                    )
            except CircuitBreakerOpen as exc:
                breaker_degraded_reason = str(exc)
                break

            total_in_tok += int(resp.get("input_tokens", 0))
            total_out_tok += int(resp.get("output_tokens", 0))
            content = resp.get("content") or ""
            tool_calls = resp.get("tool_calls") or []

            assistant_msg: dict[str, Any] = {"role": "assistant", "content": content}
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            messages.append(assistant_msg)
            log_event(
                "assistant_turn",
                {
                    "turn": turn,
                    "tool_calls": [tc["function"]["name"] for tc in tool_calls],
                    "has_content": bool(content),
                    "input_tokens": resp.get("input_tokens", 0),
                    "output_tokens": resp.get("output_tokens", 0),
                },
            )

            if not tool_calls:
                final_text = content
                break

            tool_turns += 1
            for tc in tool_calls:
                fn_name = tc["function"]["name"]
                raw_args = tc["function"].get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    tool_out = exec_tool(fn_name, parsed_args)
                except Exception as exc:
                    tool_out = {"error": str(exc)}
                serialized_out = _cap_tool_json(tool_out, tool_char_cap)
                log_event(
                    "tool_result",
                    {
                        "turn": turn,
                        "tool": fn_name,
                        "args": raw_args,
                        "ok": not (isinstance(tool_out, dict) and "error" in tool_out),
                        "chars": len(serialized_out),
                    },
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": fn_name,
                        "content": serialized_out,
                    }
                )

        if state["scopes"] is None:
            state["scopes"] = list_scopes(case_id, ctx=c)["scopes"]
        if state["computed_metrics"] is None:
            state["computed_metrics"] = compute_case_metrics(
                case_id,
                ctx=c,
                ad_unit_value_overrides=state["ad_unit_value_overrides"] or None,
            )

        validated_plan: CampaignPlan | None = None
        best_raw: dict[str, Any] | None = None
        degraded = False

        if breaker_degraded_reason:
            degraded = True
            if not state["ad_unit_value_overrides"]:
                extracted_overrides = _extract_ad_unit_overrides(req)
                if extracted_overrides:
                    state["ad_unit_value_overrides"] = extracted_overrides
                    state["computed_metrics"] = compute_case_metrics(
                        case_id,
                        ctx=c,
                        ad_unit_value_overrides=extracted_overrides,
                    )
            as_of = req["as_of"]
            scopes_res = {"scopes": state["scopes"]} if state["scopes"] is not None else list_scopes(case_id, ctx=c)
            ads_res = list_ads(case_id, source="campaign", ctx=c)
            deliveries_res = get_deliveries(case_id, as_of, ctx=c)
            del_ids = [d["delivery_id"] for d in deliveries_res["deliveries"]]
            outcomes_res = get_outcomes(del_ids, as_of, event=req["success_event"], ctx=c)
            secondary_res = get_secondary(del_ids, as_of, metric=req["secondary_metric"], ctx=c)
            limits_res = get_limits(case_id, as_of, ctx=c)
            ab_tests_res = get_ab_tests(case_id, as_of, ctx=c)
            vsegs_by_del: dict[str, list[dict[str, Any]]] = {}
            for did in del_ids:
                vseg = get_video_segments(did, as_of=as_of, ctx=c)
                if vseg["segments"]:
                    vsegs_by_del[did] = vseg["segments"]
            peers_res = get_peers(case_id, as_of=as_of, ctx=c)
            brief_obj = state["brief"] or get_brief(req["campaign_id"], ctx=c)
            validated_plan = _build_deterministic_plan(
                case_id, c, req, brief_obj, scopes_res, ads_res, deliveries_res,
                outcomes_res, secondary_res, limits_res, ab_tests_res,
                vsegs_by_del, peers_res, state["ad_unit_value_overrides"],
            )
            log_event("degraded_fallback", {"reason": breaker_degraded_reason})
        else:
            for v_attempt in range(max_validation_retries + 1):
                try:
                    raw_obj = json.loads(_strip_json_fences(final_text))
                    if isinstance(raw_obj, dict):
                        best_raw = raw_obj
                    plan = CampaignPlan.model_validate(raw_obj)
                    if plan.case_id != case_id:
                        raise ValueError(f"case_id mismatch: got {plan.case_id}, expected {case_id}")
                    alloc_chk = propose_allocation(
                        [a.model_dump() for a in plan.allocations_json],
                        state["computed_metrics"],
                        state["scopes"],
                        brief=state["brief"],
                    )
                    if not alloc_chk["valid"]:
                        raise ValueError("Allocation violations: " + "; ".join(alloc_chk["violations"]))
                    validated_plan = plan
                    break
                except Exception as exc:
                    err_msg = str(exc)
                    log_event("validation_error", {"attempt": v_attempt, "error": err_msg})
                    if v_attempt == max_validation_retries or (time.monotonic() - started_at) > timeout_limit:
                        degraded = True
                        validated_plan = _build_degraded_plan(
                            case_id,
                            best_raw,
                            state["computed_metrics"],
                            state["scopes"],
                            state["brief"],
                            c,
                            reason_note=f"Degraded fallback after validation retries: {err_msg}",
                        )
                        log_event("degraded_fallback", {"reason": err_msg})
                        break

                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"Your JSON plan failed validation: {err_msg}\n"
                                "Fix the error and output ONLY the valid JSON object."
                            ),
                        }
                    )
                    try:
                        if llm_turn_caller is not None:
                            resp = llm_turn_caller(messages, [], max_turns + v_attempt)
                        else:
                            resp = call_agent_turn(
                                case_id,
                                messages,
                                [],
                                cache_dir=cache_dir,
                                breaker=breaker,
                                max_tokens=rt["llm_max_output_tokens"],
                            )
                    except CircuitBreakerOpen as cb_exc:
                        degraded = True
                        validated_plan = _build_degraded_plan(
                            case_id, best_raw, state["computed_metrics"], state["scopes"], state["brief"], c, reason_note=str(cb_exc)
                        )
                        log_event("degraded_fallback", {"reason": str(cb_exc)})
                        break
                    total_in_tok += int(resp.get("input_tokens", 0))
                    total_out_tok += int(resp.get("output_tokens", 0))
                    final_text = resp.get("content") or ""
                    messages.append({"role": "assistant", "content": final_text})

        assert validated_plan is not None
        final_plan, corrections = reconcile_decision_metrics(validated_plan, state["computed_metrics"])
        if corrections:
            log_event("post_check_corrections", {"count": len(corrections), "corrections": corrections})

        elapsed_s = round(time.monotonic() - started_at, 3)
        log_event(
            "complete",
            {
                "degraded": degraded,
                "tool_turns": tool_turns,
                "elapsed_s": elapsed_s,
                "corrections_count": len(corrections),
                "total_input_tokens": total_in_tok,
                "total_output_tokens": total_out_tok,
                "ledger_source_ids_count": len(c.ledger.source_ids()),
                "final_plan": final_plan.model_dump(),
            },
        )
        trace_path.write_text(
            "\n".join(json.dumps(ev, ensure_ascii=False) for ev in trace_events) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return {
            "case_id": case_id,
            "plan": final_plan,
            "degraded": degraded,
            "corrections": corrections,
            "tool_turns": tool_turns,
            "elapsed_s": elapsed_s,
            "input_tokens": total_in_tok,
            "output_tokens": total_out_tok,
            "trace_path": str(trace_path),
            "ledger": c.ledger.to_dict(),
        }
    finally:
        if owns_ctx:
            c.close()
