"""Safety tests for model resolution, spend-cap/402 handling, and limited output writes."""
from __future__ import annotations

from pathlib import Path

import pytest

import usage_logger
from agent import AgentConfigError, call_agent_turn
from config import get_llm_settings, llm_ready, model_problem
from output_writer import write_output_csv
from pydantic import BaseModel
from schemas import CampaignPlan
from usage_logger import (
    SpendCapExceeded,
    reset_provider_exhausted,
    set_usage_log_path,
)


class _Resp:
    def __init__(self, status: int, payload: dict) -> None:
        self.status_code = status
        self._payload = payload
        self.headers: dict[str, str] = {}

    def json(self) -> dict:
        return self._payload


def _configure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_AGENT_MODEL", "deepseek/deepseek-v4.1-flash")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("LLM_DISABLE_ENV_FILE", "1")
    monkeypatch.setenv("LLM_MAX_SPEND_USD", "10")
    reset_provider_exhausted()
    set_usage_log_path(tmp_path / "usage.jsonl")


def test_role_model_resolution_and_display_name_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_DISABLE_ENV_FILE", "1")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_AGENT_MODEL", "deepseek/deepseek-v4.1-flash")
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    cfg = get_llm_settings("agent")
    assert cfg["model"] == "deepseek/deepseek-v4.1-flash"
    assert cfg["model_source"] == "LLM_AGENT_MODEL"
    assert llm_ready("agent")["ready"] is True

    # A display name is not an API id and must block readiness.
    assert model_problem("Gemini 3.5 Flash", "openrouter") is not None
    monkeypatch.setenv("LLM_AGENT_MODEL", "Gemini 3.5 Flash")
    ready = llm_ready("agent")
    assert ready["ready"] is False
    assert any("display name" in p for p in ready["problems"])


def test_placeholder_values_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_DISABLE_ENV_FILE", "1")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "your-openrouter-key-here")
    monkeypatch.setenv("LLM_AGENT_MODEL", "your-agent-model-here")
    ready = llm_ready("agent")
    assert ready["ready"] is False
    assert ready["key_present"] is False


def test_402_stops_further_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _configure(monkeypatch, tmp_path)
    calls = {"n": 0}

    def fake_post(*args, **kwargs):
        calls["n"] += 1
        return _Resp(402, {"error": {"message": "This request would exceed your available credits"}})

    monkeypatch.setattr("agent.httpx.post", fake_post)
    with pytest.raises(SpendCapExceeded):
        call_agent_turn("case_x", [{"role": "user", "content": "hi"}], [], cache_dir=tmp_path / "cache")
    assert usage_logger.provider_exhausted() is True
    retries_used = calls["n"]
    assert retries_used >= 2  # a 402 is retried before the account is marked exhausted

    # The latch must stop the second call before any HTTP request happens.
    with pytest.raises(SpendCapExceeded):
        call_agent_turn("case_y", [{"role": "user", "content": "hi"}], [], cache_dir=tmp_path / "cache")
    assert calls["n"] == retries_used


def test_bad_model_id_fails_fast(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "agent.httpx.post",
        lambda *a, **k: _Resp(404, {"error": {"message": "No endpoints found for model"}}),
    )
    with pytest.raises(AgentConfigError):
        call_agent_turn("case_x", [{"role": "user", "content": "hi"}], [], cache_dir=tmp_path / "cache")


class _Row(BaseModel):
    case_id: str


def test_write_output_csv_respects_case_subset(tmp_path: Path) -> None:
    input_csv = tmp_path / "in.csv"
    input_csv.write_text(
        "case_id,budget_usd\ncase_01,10\ncase_02,20\ncase_03,30\n", encoding="utf-8"
    )
    out_csv = tmp_path / "out.csv"
    plans = [
        CampaignPlan(
            case_id="case_01",
            allocations_json=[],
            unallocated_budget_usd=10,
            decision_metrics_json=[],
            creative_recommendations_json=[],
            comparisons_json=[],
            evidence_refs_json=[{"source_id": "case_01", "detail": "test"}],
            rationale="test",
        )
    ]
    write_output_csv(plans, input_csv, out_csv, case_ids=["case_01"])
    lines = out_csv.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[1].startswith("case_01,")
