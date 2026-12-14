"""Thread-safe JSONL usage logger, cumulative spend cap, and 500-case cost estimator."""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

CODE_ROOT = Path(__file__).resolve().parent
USAGE_LOG_PATH = CODE_ROOT / "evaluation" / ".usage_log.jsonl"

_LOG_LOCK = threading.Lock()
_SLOT_LOCK = threading.Lock()
_SLOT: threading.BoundedSemaphore | None = None
_SLOT_SIZE = 0
_ACTIVE_LOG_PATH: Path | None = None
_PROVIDER_EXHAUSTED = threading.Event()
_EXHAUSTED_REASON = ""


def mark_provider_exhausted(reason: str) -> None:
    """Stop all further provider calls after an out-of-credits response."""
    global _EXHAUSTED_REASON
    _EXHAUSTED_REASON = reason
    _PROVIDER_EXHAUSTED.set()


def provider_exhausted() -> bool:
    """True once a provider has reported that the account cannot pay for more calls."""
    return _PROVIDER_EXHAUSTED.is_set()


def reset_provider_exhausted() -> None:
    """Clear the provider-exhausted latch (tests and explicit operator resets only)."""
    global _EXHAUSTED_REASON
    _EXHAUSTED_REASON = ""
    _PROVIDER_EXHAUSTED.clear()


def set_usage_log_path(path: Path | None) -> None:
    """Route all subsequent usage events to ``path`` (used by each batch run)."""
    global _ACTIVE_LOG_PATH
    _ACTIVE_LOG_PATH = Path(path) if path is not None else None


def active_usage_log_path() -> Path:
    """Return the log path currently receiving usage events."""
    return _ACTIVE_LOG_PATH or USAGE_LOG_PATH

# Default USD per 1M tokens (input, output) when the provider does not return a cost
_DEFAULT_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek": (0.28, 0.42),
    "gemini-3": (0.30, 2.50),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-3-7-sonnet": (3.00, 15.00),
}


class SpendCapExceeded(RuntimeError):
    """Raised when cumulative LLM spend reaches LLM_MAX_SPEND_USD."""


def llm_concurrency() -> int:
    """Return the configured LLM_MAX_CONCURRENT (minimum 1)."""
    raw = (os.getenv("LLM_MAX_CONCURRENT") or "").strip()
    try:
        return max(1, int(float(raw)))
    except ValueError:
        return 4


@contextmanager
def llm_call_slot() -> Iterator[None]:
    """Bound simultaneous provider calls to LLM_MAX_CONCURRENT across all roles."""
    global _SLOT, _SLOT_SIZE
    size = llm_concurrency()
    with _SLOT_LOCK:
        if _SLOT is None or size != _SLOT_SIZE:
            _SLOT = threading.BoundedSemaphore(size)
            _SLOT_SIZE = size
        slot = _SLOT
    with slot:
        yield


def spend_cap_usd() -> float:
    """Return the configured hard stop in USD (0 or negative disables the cap)."""
    raw = (os.getenv("LLM_MAX_SPEND_USD") or "").strip()
    if not raw:
        return 10.0
    try:
        return float(raw)
    except ValueError:
        return 10.0


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int, cached: bool = False) -> float:
    """Estimate call cost in USD from model name or env INPUT_COST_PER_1M / OUTPUT_COST_PER_1M."""
    if cached:
        return 0.0
    env_in = os.getenv("INPUT_COST_PER_1M")
    env_out = os.getenv("OUTPUT_COST_PER_1M")
    if env_in is not None and env_out is not None:
        in_rate, out_rate = float(env_in), float(env_out)
    else:
        mlow = (model or "").lower()
        in_rate, out_rate = (0.50, 2.00)
        for prefix, rates in _DEFAULT_PRICING_PER_1M.items():
            if prefix in mlow:
                in_rate, out_rate = rates
                break
    return round((input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0, 6)


def log_usage(
    case_id: str,
    provider: str,
    model: str,
    call_type: str,
    input_tokens: int,
    output_tokens: int,
    cached: bool,
    log_path: Path | None = None,
    cost_usd: float | None = None,
) -> dict[str, Any]:
    """Append one usage event; prefer the provider-reported cost when supplied."""
    target = log_path or active_usage_log_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if cached:
        cost = 0.0
        cost_source = "cached"
    elif cost_usd is not None:
        cost = round(float(cost_usd), 6)
        cost_source = "provider"
    else:
        cost = estimate_cost_usd(model, input_tokens, output_tokens, cached=False)
        cost_source = "estimated"
    rec = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "case_id": case_id,
        "provider": provider,
        "model": model,
        "call_type": call_type,
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "cached": bool(cached),
        "cost_usd": cost,
        "cost_source": cost_source,
    }
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _LOG_LOCK:
        with target.open("a", encoding="utf-8", newline="\n") as f:
            f.write(line)
    return rec


def read_usage_records(log_path: Path | None = None) -> list[dict[str, Any]]:
    """Read all usage records, tolerating a partially written last line."""
    target = log_path or active_usage_log_path()
    if not target.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def total_spent_usd(log_path: Path | None = None) -> float:
    """Return cumulative non-cached spend recorded in the usage log."""
    return round(sum(float(r.get("cost_usd", 0.0)) for r in read_usage_records(log_path)), 6)


def check_spend_cap(log_path: Path | None = None, projected_usd: float = 0.0) -> None:
    """Raise SpendCapExceeded when cumulative (plus optional projected) spend hits the cap."""
    if _PROVIDER_EXHAUSTED.is_set():
        raise SpendCapExceeded(f"Provider credit exhaustion: {_EXHAUSTED_REASON}")
    cap = spend_cap_usd()
    if cap <= 0:
        return
    spent = total_spent_usd(log_path)
    if spent + max(0.0, projected_usd) >= cap:
        raise SpendCapExceeded(
            f"LLM spend cap reached: spent ${spent:.4f} of ${cap:.2f} (projected call ${projected_usd:.4f})"
        )


def summarize_usage_records(records: list[dict[str, Any]], total_cases: int) -> dict[str, Any]:
    """Compute per-case averages, per-model breakdown, and 500-case projections."""
    n = max(1, total_cases)
    total_in = sum(int(r.get("input_tokens", 0)) for r in records)
    total_out = sum(int(r.get("output_tokens", 0)) for r in records)
    total_cost = sum(float(r.get("cost_usd", 0.0)) for r in records)
    cached_hits = sum(1 for r in records if r.get("cached"))
    avg_in = total_in / n
    avg_out = total_out / n
    avg_cost = total_cost / n

    by_model: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in records:
        key = (str(r.get("provider", "")), str(r.get("model", "")), str(r.get("call_type", "")))
        slot = by_model.setdefault(
            key,
            {"provider": key[0], "model": key[1], "call_type": key[2], "calls": 0, "cached_hits": 0,
             "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
        )
        slot["calls"] += 1
        slot["cached_hits"] += 1 if r.get("cached") else 0
        slot["input_tokens"] += int(r.get("input_tokens", 0))
        slot["output_tokens"] += int(r.get("output_tokens", 0))
        slot["cost_usd"] = round(slot["cost_usd"] + float(r.get("cost_usd", 0.0)), 6)

    return {
        "measured_cases": total_cases,
        "total_calls": len(records),
        "cached_hits": cached_hits,
        "measured_input_tokens": total_in,
        "measured_output_tokens": total_out,
        "measured_total_tokens": total_in + total_out,
        "measured_cost_usd": round(total_cost, 6),
        "avg_tokens_per_case": round(avg_in + avg_out, 2),
        "avg_cost_per_case_usd": round(avg_cost, 6),
        "by_model": sorted(by_model.values(), key=lambda s: -s["cost_usd"]),
        "projected_500_cases": {
            "estimated_input_tokens": int(round(avg_in * 500)),
            "estimated_output_tokens": int(round(avg_out * 500)),
            "estimated_total_tokens": int(round((avg_in + avg_out) * 500)),
            "estimated_cost_usd": round(avg_cost * 500, 4),
        },
    }
