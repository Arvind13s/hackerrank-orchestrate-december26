"""Request and campaign brief retrieval tools with structural Markdown parsing and cached LLM fallback."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from tools.db import ToolContext, get_default_context
from tools.llm_client import call_json_llm


class BriefSchema(BaseModel):
    """Schema for structured campaign brief extraction."""

    campaign_id: str
    title: str
    goal: str
    audience: str
    primary_metric: str
    qualifying_outcome: str
    total_budget: str
    testing_allowance: str
    decision_deadline: str
    missing_sections: list[str] = Field(default_factory=list)


def _parse_float_or_none(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return float(s)


def get_request(case_id: str, ctx: ToolContext | None = None) -> dict[str, Any]:
    """Return a marketing request row with typed numeric fields and source_id."""
    c = ctx or get_default_context()
    reqs = c.load_requests()
    if case_id not in reqs:
        raise KeyError(f"Unknown case_id: {case_id}")
    raw = reqs[case_id]
    result = {
        "source_id": case_id,
        "case_id": raw["case_id"],
        "campaign_id": raw["campaign_id"],
        "question": raw["question"],
        "as_of": raw["as_of"],
        "decision_deadline": raw["decision_deadline"],
        "budget_usd": float(raw["budget_usd"]),
        "objective": raw["objective"],
        "success_event": raw["success_event"],
        "outcome_value_usd": _parse_float_or_none(raw.get("outcome_value_usd")),
        "incentive_cost_usd": _parse_float_or_none(raw.get("incentive_cost_usd")),
        "secondary_metric": raw["secondary_metric"],
        "secondary_operator": raw["secondary_operator"],
        "secondary_limit_pct": float(raw["secondary_limit_pct"]),
    }
    c.ledger.record("get_request", {"case_id": case_id}, [case_id])
    return result


def _parse_bold_bullet(line: str) -> tuple[str, str] | None:
    """Parse `- **Key** value` without regex using structural markers."""
    stripped = line.strip()
    if not stripped.startswith("- **"):
        return None
    end_marker = stripped.find("**", 4)
    if end_marker == -1:
        return None
    key = stripped[4:end_marker].strip().rstrip(":")
    val = stripped[end_marker + 2 :].strip()
    if val.startswith("`") and val.endswith("`") and len(val) >= 2:
        val = val[1:-1]
    return key.lower(), val


def _parse_brief_markdown_structural(md_text: str) -> dict[str, Any]:
    """Parse campaign brief Markdown by walking headings and bullet blocks."""
    title = ""
    current_section = "header"
    sections: dict[str, list[str]] = {"header": []}
    bullets: dict[str, str] = {}

    for raw_line in md_text.splitlines():
        line = raw_line.strip()
        if line.startswith("# ") and not title:
            title = line[2:].strip()
            continue
        if line.startswith("## "):
            current_section = line[3:].strip().lower()
            sections.setdefault(current_section, [])
            continue
        parsed_bullet = _parse_bold_bullet(line)
        if parsed_bullet is not None:
            bkey, bval = parsed_bullet
            bullets[bkey] = bval
            continue
        if line:
            sections.setdefault(current_section, []).append(line)

    about_text = " ".join(sections.get("what the campaign is about", [])).strip()
    return {
        "campaign_id": bullets.get("campaign id", ""),
        "title": title,
        "goal": bullets.get("goal", "") or about_text,
        "audience": bullets.get("audience", "") or about_text,
        "primary_metric": bullets.get("primary metric", ""),
        "qualifying_outcome": bullets.get("qualifying outcome", ""),
        "total_budget": bullets.get("total budget", ""),
        "testing_allowance": bullets.get("testing allowance", ""),
        "decision_deadline": bullets.get("decision deadline", ""),
        "raw_sections": {k: " ".join(v) for k, v in sections.items() if v},
    }


def _find_brief_path(campaign_id: str, dataset_dir: Path) -> Path:
    briefs_dir = dataset_dir / "campaign_briefs"
    for path in sorted(briefs_dir.glob("*.md")):
        parsed = _parse_brief_markdown_structural(path.read_text(encoding="utf-8"))
        if parsed["campaign_id"] == campaign_id:
            return path
    raise KeyError(f"Unknown campaign_id in campaign_briefs: {campaign_id}")


def get_brief(
    campaign_id: str,
    ctx: ToolContext | None = None,
    brief_path: Path | None = None,
) -> dict[str, Any]:
    """Load and parse a campaign brief structurally, falling back to cached schema-validated LLM extraction if fields are missing."""
    c = ctx or get_default_context()
    path = brief_path or _find_brief_path(campaign_id, c.dataset_dir)
    md_text = path.read_text(encoding="utf-8")
    parsed = _parse_brief_markdown_structural(md_text)
    if not parsed["campaign_id"]:
        parsed["campaign_id"] = campaign_id

    required_fields = [
        "title",
        "goal",
        "audience",
        "primary_metric",
        "qualifying_outcome",
        "total_budget",
        "testing_allowance",
        "decision_deadline",
    ]
    missing = [f for f in required_fields if not parsed.get(f)]
    extraction_mode = "structural"

    if missing:
        prompt = (
            "Extract the campaign brief fields into a strict JSON object with keys: "
            "campaign_id, title, goal, audience, primary_metric, qualifying_outcome, "
            "total_budget, testing_allowance, decision_deadline, missing_sections.\n"
            f"Markdown:\n{md_text}"
        )
        try:
            if c.llm_caller is not None:
                llm_data = c.llm_caller(prompt)
            else:
                llm_data = call_json_llm(prompt, role="brief_parser")
            validated = BriefSchema.model_validate(llm_data)
            for field in required_fields:
                if not parsed.get(field):
                    val = getattr(validated, field)
                    if val:
                        parsed[field] = val
            extraction_mode = "structural+llm_fallback"
            missing = [f for f in required_fields if not parsed.get(f)]
        except Exception:
            extraction_mode = "structural_incomplete"

    result = {
        "source_id": parsed["campaign_id"],
        "campaign_id": parsed["campaign_id"],
        "brief_path": str(path.as_posix()),
        "title": parsed["title"],
        "goal": parsed["goal"],
        "audience": parsed["audience"],
        "primary_metric": parsed["primary_metric"],
        "qualifying_outcome": parsed["qualifying_outcome"],
        "total_budget": parsed["total_budget"],
        "testing_allowance": parsed["testing_allowance"],
        "decision_deadline": parsed["decision_deadline"],
        "extraction_mode": extraction_mode,
        "missing_fields": missing,
    }
    c.ledger.record(
        "get_brief",
        {"campaign_id": campaign_id},
        [result["source_id"]],
    )
    return result
