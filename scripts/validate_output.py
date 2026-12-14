"""Strict validator for output.csv and sample_output.csv against output_json.md and DB constraints."""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CODE_ROOT = REPO_ROOT / "code"
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from metrics import compute_case_metrics  # noqa: E402
from schemas import OUTPUT_CSV_COLUMNS  # noqa: E402
from tools import EvidenceLedger, ToolContext  # noqa: E402
from tools.cli import build_evidence_packet  # noqa: E402

ALLOWED_STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}
JSON_COLUMNS = [
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
]


def _has_test_price_in_question(question: str) -> bool:
    q = question.lower()
    if not any(w in q for w in ("test", "experiment", "a/b", "ab test")):
        return False
    # Look for explicit dollar price tied to arms/experiment/fee/budget room for test
    return bool(
        re.search(r"\$\d+(?:\.\d+)?\s*(?:per\s+arm|of\s+media\s+for\s+each\s+arm|for\s+each\s+arm|each\s+arm|one-time|fee|setup)", q)
        or re.search(r"(?:experiment|test)\s+(?:cost|costs|at|budget|price)\s+[^\.\n]*\$\d+", q)
    )


def _check_operator(val: float, op: str, lim: float) -> bool:
    if op == "<=":
        return val <= lim + 1e-6
    if op == "<":
        return val < lim - 1e-6
    if op == ">=":
        return val >= lim - 1e-6
    if op == ">":
        return val > lim + 1e-6
    return False


def _is_source_after_cutoff(
    source_id: str,
    as_of: str,
    conns: dict[str, sqlite3.Connection],
) -> str | None:
    """Return an error reason if source_id points to a record created/effective after as_of."""
    if source_id.startswith("delivery_"):
        r = conns["delivery_report"].execute(
            "SELECT delivery_date FROM delivery_report WHERE delivery_id = ?", (source_id,)
        ).fetchone()
        if r and r[0] > as_of:
            return f"{source_id} delivery_date={r[0]} > as_of={as_of}"
    elif source_id.startswith("outcome-report_"):
        r = conns["outcome_reports"].execute(
            "SELECT reported_on FROM outcome_reports WHERE report_id = ?", (source_id,)
        ).fetchone()
        if r and r[0] > as_of:
            return f"{source_id} reported_on={r[0]} > as_of={as_of}"
    elif source_id.startswith("secondary-report_"):
        r = conns["secondary_reports"].execute(
            "SELECT reported_on FROM secondary_reports WHERE report_id = ?", (source_id,)
        ).fetchone()
        if r and r[0] > as_of:
            return f"{source_id} reported_on={r[0]} > as_of={as_of}"
    elif source_id.startswith("ad-limit_"):
        r = conns["ad_limits"].execute(
            "SELECT effective_on, reported_on FROM ad_limits WHERE limit_id = ?", (source_id,)
        ).fetchone()
        if r and (r[0] > as_of or r[1] > as_of):
            return f"{source_id} effective_on={r[0]}/reported_on={r[1]} > as_of={as_of}"
    elif source_id.startswith("ab-test_"):
        rows = conns["ab_tests"].execute(
            "SELECT MAX(reported_on) FROM ab_tests WHERE comparison_id = ?", (source_id,)
        ).fetchone()
        if rows and rows[0] and rows[0] > as_of:
            return f"{source_id} reported_on={rows[0]} > as_of={as_of}"
    elif source_id.startswith("video-segment_"):
        r = conns["video_segment_metrics"].execute(
            "SELECT reported_on FROM video_segment_metrics WHERE segment_report_id = ?", (source_id,)
        ).fetchone()
        if r and r[0] > as_of:
            return f"{source_id} reported_on={r[0]} > as_of={as_of}"
    return None


def _load_trace_ledger_ids(traces_dir: Path | None, case_id: str) -> set[str] | None:
    if not traces_dir:
        return None
    tpath = traces_dir / f"{case_id}.jsonl"
    if not tpath.exists():
        return None
    # Collect source_ids from ledger or tool calls in trace if recorded
    ids: set[str] = set()
    for line in tpath.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        ev = json.loads(line)
        if "source_ids" in ev and isinstance(ev["source_ids"], list):
            ids.update(ev["source_ids"])
    return ids or None


def validate_csv(
    output_csv: Path,
    input_csv: Path,
    dataset_dir: Path,
    traces_dir: Path | None = None,
    strict_lf: bool = True,
) -> dict[str, Any]:
    errors: list[str] = []
    if not output_csv.exists():
        return {"passed": False, "errors": [f"Missing output file: {output_csv}"], "rows": 0}

    raw_bytes = output_csv.read_bytes()
    try:
        raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"File is not valid UTF-8: {exc}")

    if strict_lf and b"\r\n" in raw_bytes:
        crlf_count = raw_bytes.count(b"\r\n")
        errors.append(f"File contains CRLF line endings ({crlf_count} lines); LF required.")

    with input_csv.open("r", encoding="utf-8", newline="") as f:
        req_rows = list(csv.DictReader(f))
    req_by_id = {r["case_id"]: r for r in req_rows}
    expected_ids = [r["case_id"] for r in req_rows]

    with output_csv.open("r", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        try:
            header = next(reader)
        except StopIteration:
            return {"passed": False, "errors": ["Output CSV is empty."], "rows": 0}
        if header != OUTPUT_CSV_COLUMNS:
            errors.append(f"Header mismatch: got {header}, expected {OUTPUT_CSV_COLUMNS}")
            return {"passed": False, "errors": errors, "rows": 0}
        data_rows = list(reader)

    if len(data_rows) != len(expected_ids):
        errors.append(f"Row count mismatch: got {len(data_rows)}, expected {len(expected_ids)}")

    seen_ids: list[str] = []
    ctx = ToolContext(dataset_dir=dataset_dir, ledger=EvidenceLedger())
    conns = {
        "case_scopes": ctx.conn("case_scopes"),
        "ads": ctx.conn("ads"),
        "delivery_report": ctx.conn("delivery_report"),
        "outcome_reports": ctx.conn("outcome_reports"),
        "secondary_reports": ctx.conn("secondary_reports"),
        "ad_limits": ctx.conn("ad_limits"),
        "ab_tests": ctx.conn("ab_tests"),
        "video_segment_metrics": ctx.conn("video_segment_metrics"),
    }

    try:
        for row_idx, raw_row in enumerate(data_rows, start=2):
            if len(raw_row) != len(OUTPUT_CSV_COLUMNS):
                errors.append(f"Row {row_idx}: column count {len(raw_row)} != {len(OUTPUT_CSV_COLUMNS)}")
                continue
            row = dict(zip(OUTPUT_CSV_COLUMNS, raw_row))
            cid = row["case_id"]
            seen_ids.append(cid)
            if cid not in req_by_id:
                errors.append(f"Row {row_idx} ({cid}): unknown case_id not in {input_csv.name}")
                continue

            req = req_by_id[cid]
            as_of = req["as_of"]
            budget_usd = float(req["budget_usd"])
            campaign_id = req["campaign_id"]

            # Parse all 5 JSON columns
            parsed_cols: dict[str, list[dict[str, Any]]] = {}
            parse_ok = True
            for col in JSON_COLUMNS:
                cell = row[col]
                if "\n" in cell or "\r" in cell:
                    errors.append(f"{cid} {col}: JSON cell must be single-line.")
                try:
                    val = json.loads(cell)
                except json.JSONDecodeError as exc:
                    errors.append(f"{cid} {col}: invalid JSON ({exc}).")
                    parse_ok = False
                    continue
                if not isinstance(val, list) or any(not isinstance(x, dict) for x in val):
                    errors.append(f"{cid} {col}: must be a JSON array of objects.")
                    parse_ok = False
                    continue
                parsed_cols[col] = val

            if not parse_ok:
                continue

            # Build DB ground-truth metrics + evidence packet ledger for this case
            case_ctx = ToolContext(
                dataset_dir=dataset_dir,
                ledger=EvidenceLedger(case_id=cid),
                connections=ctx.connections,
                requests_override=ctx.load_requests(),
                _owns_connections=False,
            )
            packet = build_evidence_packet(cid, ctx=case_ctx)
            cm = compute_case_metrics(cid, ctx=case_ctx)
            cand_map = {(c["ad_variant_id"], c["scope"]["scope_id"]): c for c in cm["candidates"]}
            scope_map = {s["scope_id"]: s for s in packet["scopes"]["scopes"]}
            campaign_ads = {a["ad_id"]: a for a in packet["ads"]["ads"]}

            # 1. Allocations & budget checks
            allocs = parsed_cols["allocations_json"]
            alloc_sum = 0.0
            scope_totals: dict[str, float] = defaultdict(float)
            for a in allocs:
                if not {"ad_variant_id", "scope", "allocation_usd"}.issubset(a.keys()):
                    errors.append(f"{cid} allocations_json: missing required keys in {a}")
                    continue
                aid = a["ad_variant_id"]
                sc = a["scope"]
                sid = sc.get("scope_id") if isinstance(sc, dict) else None
                amt = a["allocation_usd"]
                if not isinstance(amt, (int, float)) or amt < 0:
                    errors.append(f"{cid} allocation ({aid}, {sid}): invalid negative/non-numeric amount {amt}")
                    continue
                if aid not in campaign_ads:
                    errors.append(f"{cid} allocation ({aid}, {sid}): ad_id does not belong to {campaign_id}")
                if sid not in scope_map:
                    errors.append(f"{cid} allocation ({aid}, {sid}): scope_id does not belong to {cid}")
                elif not scope_map[sid]["eligible"]:
                    errors.append(f"{cid} allocation ({aid}, {sid}): scope is not eligible (eligible=0)")
                cand = cand_map.get((aid, sid))
                if cand is not None:
                    cap = cand["headroom"]["max_sensible_spend_usd"]
                    if amt > cap + 1e-6:
                        errors.append(f"{cid} allocation ({aid}, {sid}): ${amt} exceeds headroom/cap ${cap}")
                scope_totals[sid or ""] += float(amt)
                alloc_sum += float(amt)

            for sid, stot in scope_totals.items():
                if sid in scope_map and scope_map[sid]["max_spend_usd"] is not None:
                    if stot > float(scope_map[sid]["max_spend_usd"]) + 1e-6:
                        errors.append(f"{cid} scope {sid}: combined spend ${stot} > scope cap ${scope_map[sid]['max_spend_usd']}")

            if alloc_sum > budget_usd + 1e-6:
                errors.append(f"{cid}: sum(allocations)=${alloc_sum} > budget=${budget_usd}")

            try:
                unalloc = float(row["unallocated_budget_usd"])
                if abs(unalloc - (budget_usd - alloc_sum)) > 1e-6:
                    errors.append(
                        f"{cid}: unallocated_budget_usd={unalloc} != budget({budget_usd}) - allocs({alloc_sum})"
                    )
            except ValueError:
                errors.append(f"{cid}: non-numeric unallocated_budget_usd={row['unallocated_budget_usd']!r}")

            # 2. Decision metrics checks
            for dm in parsed_cols["decision_metrics_json"]:
                if not {"ad_variant_id", "scope", "primary", "secondary"}.issubset(dm.keys()):
                    errors.append(f"{cid} decision_metrics_json: missing required keys in {dm}")
                    continue
                aid = dm["ad_variant_id"]
                sid = dm["scope"].get("scope_id") if isinstance(dm["scope"], dict) else None
                p = dm["primary"]
                s = dm["secondary"]
                for part_name, part_obj in (("primary", p), ("secondary", s)):
                    if not {"name", "value", "unit", "status"}.issubset(part_obj.keys()):
                        errors.append(f"{cid} ({aid},{sid}) {part_name}: missing keys")
                    st = part_obj.get("status")
                    if st not in ALLOWED_STATUSES:
                        errors.append(f"{cid} ({aid},{sid}) {part_name}: invalid status {st!r}")
                    if st == "pending" and part_obj.get("value") is not None:
                        errors.append(f"{cid} ({aid},{sid}) {part_name}: pending value must be null, got {part_obj.get('value')!r}")

                if not {"operator", "limit", "meets_limit"}.issubset(s.keys()):
                    errors.append(f"{cid} ({aid},{sid}) secondary: missing operator/limit/meets_limit")
                else:
                    s_val = s.get("value")
                    ml = s.get("meets_limit")
                    if s_val is None:
                        if ml is not None:
                            errors.append(f"{cid} ({aid},{sid}) secondary: meets_limit must be null when value is null")
                    else:
                        expected_ml = _check_operator(float(s_val), s["operator"], float(s["limit"]))
                        if ml is not expected_ml:
                            errors.append(
                                f"{cid} ({aid},{sid}) secondary: meets_limit={ml} inconsistent with "
                                f"{s_val} {s['operator']} {s['limit']} (expected {expected_ml})"
                            )

                # Pending outcome/secondary in DB must never be reported as numeric 0
                cand = cand_map.get((aid, sid))
                if cand is not None:
                    if cand["primary"]["status"] == "pending" and p.get("value") is not None:
                        errors.append(f"{cid} ({aid},{sid}): DB primary is pending at {as_of}, value must be null (got {p.get('value')!r})")
                    if cand["secondary"]["status"] == "pending" and s.get("value") is not None:
                        errors.append(f"{cid} ({aid},{sid}): DB secondary is pending at {as_of}, value must be null (got {s.get('value')!r})")

            # 3. Creative recommendations checks
            for cr in parsed_cols["creative_recommendations_json"]:
                if not {"ad_variant_id", "element", "proposed_change"}.issubset(cr.keys()):
                    errors.append(f"{cid} creative_recommendations_json: missing required keys in {cr}")
                if not cr.get("reference") or not str(cr["reference"]).strip():
                    errors.append(f"{cid} creative_recommendations_json: missing non-empty `reference` in {cr}")

            # 4. Comparisons checks
            comps = parsed_cols["comparisons_json"]
            for comp in comps:
                if not {"status", "comparison_id", "arms", "varied", "held_fixed"}.issubset(comp.keys()):
                    errors.append(f"{cid} comparisons_json: missing required keys in {comp}")
                    continue
                if comp["status"] == "proposed" and comp.get("comparison_id") is not None:
                    errors.append(f"{cid} comparisons_json: proposed comparison must have null comparison_id")
                for lf in ("arms", "varied", "held_fixed"):
                    if not isinstance(comp.get(lf), list) or any(not isinstance(x, str) for x in comp[lf]):
                        errors.append(f"{cid} comparisons_json: {lf} must be list[str]")

            if _has_test_price_in_question(req["question"]):
                proposed_comps = [c for c in comps if c.get("status") == "proposed"]
                if not proposed_comps or not any(
                    {"estimated_cost_usd", "available_for_test_usd", "fits_budget"}.issubset(c.keys())
                    for c in proposed_comps
                ):
                    errors.append(f"{cid} comparisons_json: request gives test prices but proposed test lacks estimated_cost_usd/available_for_test_usd/fits_budget")

            # 5. Evidence refs & ledger / cutoff check
            trace_ids = _load_trace_ledger_ids(traces_dir, cid)
            allowed_ids = trace_ids if trace_ids is not None else case_ctx.ledger.source_ids()
            for ref in parsed_cols["evidence_refs_json"]:
                if not {"source_id", "detail"}.issubset(ref.keys()):
                    errors.append(f"{cid} evidence_refs_json: missing source_id/detail in {ref}")
                    continue
                sid = ref["source_id"]
                if sid not in allowed_ids:
                    errors.append(f"{cid} evidence_refs_json: source_id {sid!r} not in case evidence ledger")
                cutoff_err = _is_source_after_cutoff(sid, as_of, conns)
                if cutoff_err:
                    errors.append(f"{cid} evidence_refs_json: post-cutoff evidence {cutoff_err}")

            if not row["rationale"].strip():
                errors.append(f"{cid}: rationale is empty")

        missing_cases = set(expected_ids) - set(seen_ids)
        dup_cases = [c for c in seen_ids if seen_ids.count(c) > 1]
        if missing_cases:
            errors.append(f"Missing case_ids: {sorted(missing_cases)[:10]}")
        if dup_cases:
            errors.append(f"Duplicate case_ids: {sorted(set(dup_cases))[:10]}")
    finally:
        ctx.close()

    return {
        "passed": len(errors) == 0,
        "output_csv": str(output_csv),
        "input_csv": str(input_csv),
        "rows_checked": len(data_rows),
        "error_count": len(errors),
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate campaign output CSV against output_json.md and DB constraints.")
    parser.add_argument("--output", default=str(REPO_ROOT / "output.csv"), help="Output CSV to validate.")
    parser.add_argument("--input", default=str(REPO_ROOT / "dataset" / "marketing_requests.csv"), help="Input requests CSV.")
    parser.add_argument("--dataset-dir", default=str(REPO_ROOT / "dataset"), help="Dataset directory.")
    parser.add_argument("--traces-dir", default=str(REPO_ROOT / "code" / "traces"), help="Optional traces dir.")
    parser.add_argument("--allow-crlf", action="store_true", help="Allow CRLF line endings (e.g. when inspecting dataset/sample_output.csv).")
    args = parser.parse_args(argv)

    tdir = Path(args.traces_dir) if args.traces_dir else None
    res = validate_csv(
        output_csv=Path(args.output),
        input_csv=Path(args.input),
        dataset_dir=Path(args.dataset_dir),
        traces_dir=tdir,
        strict_lf=not args.allow_crlf,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
