"""Deterministic CSV output writer enforcing submission ordering, UTF-8/LF, and compact JSON."""
from __future__ import annotations

import csv
import sys
from pathlib import Path
from typing import Any, Iterable

CODE_ROOT = Path(__file__).resolve().parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from schemas import CampaignPlan, OUTPUT_CSV_COLUMNS, plan_to_csv_row  # noqa: E402


def write_output_csv(
    plans: Iterable[CampaignPlan | dict[str, Any]],
    input_csv_path: Path,
    output_csv_path: Path,
    case_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Write validated plans to output_csv_path preserving exact input_csv_path case_id order.

    Ordering convention: preserves the exact row order of the input requests CSV
    (which matches sample_output.csv and numeric case_id ascending order).
    When ``case_ids`` is given (e.g. --limit), only those rows are written.
    Format: UTF-8, LF line endings, compact single-line JSON (separators=(',', ':'), ensure_ascii=False).
    """
    with input_csv_path.open("r", encoding="utf-8", newline="") as f:
        input_order = [row["case_id"] for row in csv.DictReader(f)]
    if case_ids is not None:
        wanted = set(case_ids)
        input_order = [cid for cid in input_order if cid in wanted]

    plan_by_id: dict[str, CampaignPlan] = {}
    for item in plans:
        plan = item if isinstance(item, CampaignPlan) else CampaignPlan.model_validate(item)
        if plan.case_id in plan_by_id:
            raise ValueError(f"Duplicate plan for case_id={plan.case_id}")
        plan_by_id[plan.case_id] = plan

    missing = [cid for cid in input_order if cid not in plan_by_id]
    extra = [cid for cid in plan_by_id if cid not in set(input_order)]
    if missing:
        raise ValueError(f"Missing plans for {len(missing)} case_ids: {missing[:5]}")
    if extra:
        raise ValueError(f"Unexpected extra case_ids not in input CSV: {extra[:5]}")

    output_csv_path.parent.mkdir(parents=True, exist_ok=True)
    with output_csv_path.open("w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_CSV_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for cid in input_order:
            writer.writerow(plan_to_csv_row(plan_by_id[cid]))

    return {
        "output_csv": str(output_csv_path),
        "rows_written": len(input_order),
        "encoding": "utf-8",
        "line_ending": "LF",
        "ordering": "input_csv_order",
    }
