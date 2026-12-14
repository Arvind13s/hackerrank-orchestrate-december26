"""Post-run quality guards detecting degenerate patterns, silent degradation, empty rows, and placeholders."""
from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path
from typing import Any


def check_output_guards(
    output_csv: Path,
    input_csv: Path,
    traces_dir: Path | None = None,
    max_same_pattern_pct: float = 30.0,
    max_unallocated_full_pct: float = 25.0,
) -> dict[str, Any]:
    """Run batch quality guards and return {passed, violations, stats}."""
    with input_csv.open("r", encoding="utf-8", newline="") as f:
        budgets = {r["case_id"]: float(r["budget_usd"]) for r in csv.DictReader(f)}

    with output_csv.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    violations: list[str] = []
    if not rows:
        return {"passed": False, "violations": ["Output CSV has 0 data rows."], "stats": {}}

    pattern_counts: Counter[tuple[Any, ...]] = Counter()
    unalloc_full_count = 0
    all_empty_rows: list[str] = []
    unexplained_degraded: list[str] = []

    json_cols = [
        "allocations_json",
        "decision_metrics_json",
        "creative_recommendations_json",
        "comparisons_json",
        "evidence_refs_json",
    ]

    for row in rows:
        cid = row["case_id"]
        allocs = json.loads(row["allocations_json"])

        # Normalize allocation signature to catch repetitive copy-paste or trivial patterns
        pat = tuple(
            sorted(
                (
                    str(a.get("ad_variant_id")),
                    str((a.get("scope") or {}).get("scope_id")),
                    round(float(a.get("allocation_usd", 0.0)), 2),
                )
                for a in allocs
            )
        )
        pattern_counts[pat] += 1

        if all(row[c].strip() == "[]" for c in json_cols):
            all_empty_rows.append(cid)

        budget = budgets.get(cid)
        if budget is not None:
            unalloc = float(row["unallocated_budget_usd"])
            if abs(unalloc - budget) <= 1e-6:
                unalloc_full_count += 1

        if traces_dir is not None:
            tpath = traces_dir / f"{cid}.jsonl"
            if tpath.exists():
                events = [json.loads(ln) for ln in tpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
                is_deg = any(e.get("event") == "complete" and e.get("degraded") is True for e in events)
                has_reason = any(
                    e.get("event") == "degraded_fallback" and str(e.get("reason", "")).strip()
                    for e in events
                )
                if is_deg and not has_reason:
                    unexplained_degraded.append(cid)

    n = len(rows)
    top_pat, top_cnt = pattern_counts.most_common(1)[0]
    top_pct = round(100.0 * top_cnt / n, 2)
    unalloc_full_pct = round(100.0 * unalloc_full_count / n, 2)

    if n >= 5 and top_pct > max_same_pattern_pct:
        violations.append(
            f"Same allocation pattern repeated in {top_cnt}/{n} rows ({top_pct}% > {max_same_pattern_pct}%): {top_pat}"
        )
    if unexplained_degraded:
        violations.append(
            f"Degraded rows missing trace reason ({len(unexplained_degraded)}): {unexplained_degraded[:5]}"
        )
    if all_empty_rows:
        violations.append(
            f"Rows with all-empty JSON columns ({len(all_empty_rows)}): {all_empty_rows[:5]}"
        )
    if unalloc_full_pct > max_unallocated_full_pct:
        violations.append(
            f"unallocated == budget in {unalloc_full_count}/{n} rows ({unalloc_full_pct}% > {max_unallocated_full_pct}%)"
        )

    return {
        "passed": len(violations) == 0,
        "violations": violations,
        "stats": {
            "total_rows": n,
            "top_pattern_count": top_cnt,
            "top_pattern_pct": top_pct,
            "unallocated_eq_budget_count": unalloc_full_count,
            "unallocated_eq_budget_pct": unalloc_full_pct,
            "all_empty_count": len(all_empty_rows),
            "unexplained_degraded_count": len(unexplained_degraded),
        },
    }
