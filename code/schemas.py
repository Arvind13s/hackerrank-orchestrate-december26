"""Pydantic schemas matching output_json.md and sample_output.csv superset contract."""
from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MetricStatus = Literal["confirmed", "pending", "unavailable", "partial_window", "projected"]

OUTPUT_CSV_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


class ScopeRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: str


class AllocationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ad_variant_id: str
    scope: ScopeRef
    allocation_usd: float = Field(ge=0)


class PrimaryMetric(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    value: float | int | None
    unit: str
    status: MetricStatus


class SecondaryMetric(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    value: float | None
    unit: str
    status: MetricStatus
    operator: str
    limit: float
    meets_limit: bool | None
    numerator: int | None = None
    denominator: int | None = None


class DecisionMetricItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    ad_variant_id: str
    scope: ScopeRef
    spend_usd: float | None = None
    qualifying_outcomes: int | None = None
    primary: PrimaryMetric
    secondary: SecondaryMetric


class CreativeRecommendationItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    ad_variant_id: str | None = None
    element: str
    proposed_change: str
    reference: str | None = None
    reason: str | None = None
    source_id: str | None = None


class ComparisonItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: Literal["analyzed", "proposed"]
    comparison_id: str | None = None
    arms: list[str]
    varied: list[str]
    held_fixed: list[str]
    finding: str | None = None
    decision_rule: str | None = None
    estimated_cost_usd: float | None = None
    available_for_test_usd: float | None = None
    fits_budget: bool | None = None
    fits_deadline: bool | None = None

    @field_validator("arms", "varied", "held_fixed", mode="before")
    @classmethod
    def _coerce_to_list(cls, value: object) -> object:
        """Accept a single string (a common LLM shape slip) as a one-item list."""
        if value is None:
            return []
        if isinstance(value, str):
            return [value] if value.strip() else []
        return value


class EvidenceRefItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    source_id: str
    detail: str


class CampaignPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str
    allocations_json: list[AllocationItem]
    unallocated_budget_usd: float = Field(ge=0)
    decision_metrics_json: list[DecisionMetricItem]
    creative_recommendations_json: list[CreativeRecommendationItem]
    comparisons_json: list[ComparisonItem]
    evidence_refs_json: list[EvidenceRefItem]
    rationale: str


def _fmt_num(val: float) -> str:
    r = round(float(val), 2)
    if abs(r - round(r)) < 1e-9:
        return str(int(round(r)))
    return str(r)


def _compact_json(items: list[BaseModel]) -> str:
    payload = [item.model_dump(exclude_none=False) for item in items]
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def plan_to_csv_row(plan: CampaignPlan) -> dict[str, str]:
    """Serialize a validated CampaignPlan to a single-line compact CSV dict."""
    # Omit optional None fields in creative_recommendations and comparisons to match output_json.md cleanly
    allocs = [a.model_dump() for a in plan.allocations_json]
    dms = []
    for dm in plan.decision_metrics_json:
        d = dm.model_dump()
        if d.get("spend_usd") is None:
            d.pop("spend_usd", None)
        if d.get("qualifying_outcomes") is None:
            d.pop("qualifying_outcomes", None)
        sec = d["secondary"]
        if sec.get("numerator") is None:
            sec.pop("numerator", None)
        if sec.get("denominator") is None:
            sec.pop("denominator", None)
        dms.append(d)

    cres = [
        c.model_dump(exclude_none=True)
        for c in plan.creative_recommendations_json
    ]
    # Keep ad_variant_id even when null (new idea with no base variant)
    for orig, dumped in zip(plan.creative_recommendations_json, cres):
        if orig.ad_variant_id is None:
            dumped["ad_variant_id"] = None

    comps = []
    for comp in plan.comparisons_json:
        d = comp.model_dump(exclude_none=True)
        if comp.comparison_id is None:
            d["comparison_id"] = None
        comps.append(d)

    refs = [r.model_dump() for r in plan.evidence_refs_json]

    return {
        "case_id": plan.case_id,
        "allocations_json": json.dumps(allocs, ensure_ascii=False, separators=(",", ":")),
        "unallocated_budget_usd": _fmt_num(plan.unallocated_budget_usd),
        "decision_metrics_json": json.dumps(dms, ensure_ascii=False, separators=(",", ":")),
        "creative_recommendations_json": json.dumps(cres, ensure_ascii=False, separators=(",", ":")),
        "comparisons_json": json.dumps(comps, ensure_ascii=False, separators=(",", ":")),
        "evidence_refs_json": json.dumps(refs, ensure_ascii=False, separators=(",", ":")),
        "rationale": " ".join(plan.rationale.splitlines()).strip(),
    }
