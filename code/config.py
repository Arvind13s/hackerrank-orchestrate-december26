"""Runtime configuration, paths, and environment loading.

Model resolution honours the documented `.env` names:

    LLM_AGENT_MODEL, LLM_EVAL_MODEL, LLM_VISION_MODEL
    (legacy aliases AGENT_MODEL / EVAL_MODEL / VLM_MODEL / LLM_MODEL still resolve last)

Placeholder values such as ``your-openrouter-key-here`` are treated as unset so a
half-filled template can never be mistaken for a working configuration.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
DATASET_DIR = REPO_ROOT / "dataset"
CACHE_DIR = CODE_DIR / ".cache"

SQLITE_FILES = {
    "case_scopes": "case_scopes.sqlite",
    "ads": "ads.sqlite",
    "delivery_report": "delivery_report.sqlite",
    "outcome_reports": "outcome_reports.sqlite",
    "secondary_reports": "secondary_reports.sqlite",
    "ad_limits": "ad_limits.sqlite",
    "ab_tests": "ab_tests.sqlite",
    "video_segment_metrics": "video_segment_metrics.sqlite",
}

_PLACEHOLDER_VALUES = {
    "",
    "none",
    "null",
    "todo",
    "changeme",
    "change-me",
    "replace-me",
    "your-key-here",
    "your-api-key",
    "your-openrouter-key-here",
    "your-openai-key-here",
    "your-gemini-key-here",
    "your-anthropic-key-here",
}

# Roles map to the documented env names, then to legacy aliases, then to LLM_MODEL.
_ROLE_MODEL_ENV: dict[str, tuple[str, ...]] = {
    "agent": ("LLM_AGENT_MODEL", "AGENT_MODEL"),
    "eval": ("LLM_EVAL_MODEL", "EVAL_MODEL", "LLM_JUDGE_MODEL", "JUDGE_MODEL"),
    "evaluator": ("LLM_EVAL_MODEL", "EVAL_MODEL", "LLM_JUDGE_MODEL", "JUDGE_MODEL"),
    "judge": ("LLM_JUDGE_MODEL", "JUDGE_MODEL", "LLM_EVAL_MODEL", "EVAL_MODEL"),
    "vision": ("LLM_VISION_MODEL", "VISION_MODEL", "VLM_MODEL"),
    "vlm": ("LLM_VISION_MODEL", "VISION_MODEL", "VLM_MODEL"),
    "brief_parser": ("LLM_BRIEF_MODEL", "LLM_AGENT_MODEL", "AGENT_MODEL"),
    "creative_inspector": ("LLM_CREATIVE_MODEL", "LLM_AGENT_MODEL", "AGENT_MODEL"),
}

_PROVIDER_KEY_ENV = {
    "openrouter": ("OPENROUTER_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEY",),
}

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]*$")


def load_env() -> None:
    """Load environment variables from repo-root .env if present.

    ``LLM_DISABLE_ENV_FILE=1`` makes the process ignore `.env` entirely, which the
    test suite uses to stay hermetic and never touch a real provider.
    """
    if clean_value(os.getenv("LLM_DISABLE_ENV_FILE")) not in {"", "0", "false", "no"}:
        return
    env_path = REPO_ROOT / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)


def clean_value(value: str | None) -> str:
    """Return a stripped env value, or '' when it is blank or an obvious placeholder."""
    if value is None:
        return ""
    s = str(value).strip().strip('"').strip("'").strip()
    if not s:
        return ""
    low = s.lower()
    if low in _PLACEHOLDER_VALUES:
        return ""
    if low.startswith(("your-", "your_")):
        return ""
    if low.endswith(("-here", "_here")):
        return ""
    if re.search(r"<[^>]*>", s):  # <YOUR KEY>, <model-id>
        return ""
    if s in {"...", "-", "?"}:
        return ""
    return s


def _env_float(name: str, default: float) -> float:
    raw = clean_value(os.getenv(name))
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = clean_value(os.getenv(name))
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def resolve_provider() -> str:
    """Return the configured provider, auto-detecting from a present API key."""
    provider = clean_value(os.getenv("LLM_PROVIDER")).lower()
    if provider:
        return provider
    for name, keys in _PROVIDER_KEY_ENV.items():
        if any(clean_value(os.getenv(k)) for k in keys):
            return name
    return ""


def model_problem(model: str, provider: str) -> str | None:
    """Return a human-readable problem when a model id cannot work with the provider."""
    if not model:
        return "no model configured (set LLM_AGENT_MODEL / LLM_EVAL_MODEL / LLM_VISION_MODEL)"
    if " " in model:
        return (
            f"model {model!r} looks like a display name, not an API id; "
            "use the provider slug (for OpenRouter: vendor/model, e.g. google/gemini-3.5-flash)"
        )
    if provider in {"openrouter", "openai", "anthropic"}:
        vendor, _, name = model.partition("/")
        name = name.split(":", 1)[0]
        if not vendor or not name or not _SLUG_RE.match(vendor) or not _SLUG_RE.match(name):
            return f"model {model!r} is missing the vendor/ prefix required by {provider}"
    return None


def api_key_for_provider(provider: str) -> str:
    """Return the API key for the provider, falling back to any configured key."""
    for name in _PROVIDER_KEY_ENV.get(provider, ()):  # provider-specific first
        key = clean_value(os.getenv(name))
        if key:
            return key
    for keys in _PROVIDER_KEY_ENV.values():
        for name in keys:
            key = clean_value(os.getenv(name))
            if key:
                return key
    return ""


def get_llm_settings(role: str = "agent") -> dict[str, str]:
    """Return provider, model, api_key, base_url, and model source for a role."""
    load_env()
    provider = resolve_provider()
    candidates = _ROLE_MODEL_ENV.get(role.lower(), (f"LLM_{role.upper()}_MODEL", f"{role.upper()}_MODEL"))
    model = ""
    model_source = ""
    for env_name in (*candidates, "LLM_MODEL"):
        value = clean_value(os.getenv(env_name))
        if value:
            model = value
            model_source = env_name
            break

    api_key = api_key_for_provider(provider)
    base_url = clean_value(os.getenv("OPENAI_BASE_URL")) or (
        "https://openrouter.ai/api/v1" if provider == "openrouter" else "https://api.openai.com/v1"
    )
    return {
        "role": role,
        "provider": provider,
        "model": model,
        "model_source": model_source,
        "api_key": api_key,
        "base_url": base_url,
    }


def llm_ready(role: str = "agent") -> dict[str, Any]:
    """Return readiness details for a role, including every blocking problem."""
    cfg = get_llm_settings(role=role)
    problems: list[str] = []
    if not cfg["provider"]:
        problems.append("LLM_PROVIDER is not set and no provider API key was found")
    if not cfg["model"]:
        role_env = (_ROLE_MODEL_ENV.get(role.lower()) or (f"LLM_{role.upper()}_MODEL",))[0]
        problems.append(f"no model for role {role!r}: set {role_env} (placeholder values are ignored)")
    model_issue = model_problem(cfg["model"], cfg["provider"])
    if model_issue:
        problems.append(model_issue)
    if not cfg["api_key"]:
        problems.append(f"no API key for provider {cfg['provider'] or '(none)'}")
    return {
        "role": role,
        "ready": not problems,
        "provider": cfg["provider"],
        "model": cfg["model"],
        "model_source": cfg["model_source"],
        "base_url": cfg["base_url"],
        "key_present": bool(cfg["api_key"]),
        "problems": problems,
    }


def is_llm_configured(role: str = "agent") -> bool:
    """True only when provider, a valid model slug, and an API key are all present."""
    return bool(llm_ready(role=role)["ready"])


def get_runtime_settings() -> dict[str, Any]:
    """Return concurrency, timeout, cost cap, and tool-size settings from env."""
    load_env()
    return {
        "max_workers": _env_int("MAX_WORKERS", 8),
        "case_timeout_s": _env_float("CASE_TIMEOUT_S", 120.0),
        "circuit_breaker_threshold": _env_int("CIRCUIT_BREAKER_THRESHOLD", 5),
        "fallback_model": clean_value(os.getenv("FALLBACK_MODEL")),
        "max_tool_result_chars": _env_int("MAX_TOOL_RESULT_CHARS", 16000),
        "max_tokens_per_case": _env_int("MAX_TOKENS_PER_CASE", 120000),
        # Cost/latency controls
        "llm_max_spend_usd": _env_float("LLM_MAX_SPEND_USD", 10.0),
        "llm_max_turns": _env_int("LLM_MAX_TURNS_PER_CASE", 4),
        "llm_max_concurrent": _env_int("LLM_MAX_CONCURRENT", 4),
        "llm_temperature": _env_float("LLM_TEMPERATURE", 0.0),
        "llm_reasoning": clean_value(os.getenv("LLM_REASONING")).lower() or "off",
        "llm_timeout_s": _env_float("LLM_CALL_TIMEOUT_S", 90.0),
        "llm_call_retries": _env_int("LLM_CALL_RETRIES", 3),
        "llm_max_output_tokens": _env_int("LLM_MAX_OUTPUT_TOKENS", 4000),
    }
