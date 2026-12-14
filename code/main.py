"""CLI entry point for single-case, sample, dry-run cost estimation, and 500-case batch execution."""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

CODE_ROOT = Path(__file__).resolve().parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from agent import (  # noqa: E402
    AgentConfigError,
    CircuitBreaker,
    _build_degraded_plan,
    get_agent_usage_records,
    reset_agent_usage_records,
    run_case,
)
from config import (  # noqa: E402
    CACHE_DIR,
    DATASET_DIR,
    REPO_ROOT,
    get_llm_settings,
    get_runtime_settings,
    llm_ready,
)
from creative import get_creative_usage_records, reset_creative_usage_records  # noqa: E402
from guards import check_output_guards  # noqa: E402
from metrics import compute_case_metrics  # noqa: E402
from output_writer import write_output_csv  # noqa: E402
from schemas import CampaignPlan, plan_to_csv_row  # noqa: E402
from tools import EvidenceLedger, ToolContext, get_brief, list_scopes  # noqa: E402
from usage_logger import (  # noqa: E402
    SpendCapExceeded,
    USAGE_LOG_PATH,
    set_usage_log_path,
    summarize_usage_records,
)


def _compare_to_sample(case_id: str, csv_row: dict[str, str]) -> dict[str, Any] | None:
    sample_path = DATASET_DIR / "sample_output.csv"
    if not sample_path.exists():
        return None
    with sample_path.open("r", encoding="utf-8", newline="") as f:
        sample = next((r for r in csv.DictReader(f) if r["case_id"] == case_id), None)
    if sample is None:
        return None

    got_allocs = json.loads(csv_row["allocations_json"])
    exp_allocs = json.loads(sample["allocations_json"])
    got_dms = {(d["ad_variant_id"], d["scope"]["scope_id"]): d for d in json.loads(csv_row["decision_metrics_json"])}
    exp_dms = {(d["ad_variant_id"], d["scope"]["scope_id"]): d for d in json.loads(sample["decision_metrics_json"])}
    dm_matches = sum(
        1
        for k, ev in exp_dms.items()
        if k in got_dms
        and got_dms[k]["primary"]["value"] == ev["primary"]["value"]
        and got_dms[k]["primary"]["status"] == ev["primary"]["status"]
        and got_dms[k]["secondary"]["value"] == ev["secondary"]["value"]
        and got_dms[k]["secondary"]["status"] == ev["secondary"]["status"]
    )
    return {
        "allocations_exact_match": got_allocs == exp_allocs,
        "got_allocations": got_allocs,
        "sample_allocations": exp_allocs,
        "unallocated_match": str(csv_row["unallocated_budget_usd"]) == str(sample["unallocated_budget_usd"]),
        "got_unallocated": csv_row["unallocated_budget_usd"],
        "sample_unallocated": sample["unallocated_budget_usd"],
        "decision_metrics_matched": f"{dm_matches}/{len(exp_dms)}",
    }


def run_batch(
    input_csv: Path,
    output_csv: Path,
    workers: int | None = None,
    case_timeout_s: float | None = None,
    limit: int | None = None,
    resume: bool = True,
    verbose: bool = False,
    cache_dir: Path | None = None,
    trace_dir: Path | None = None,
    usage_log_path: Path | None = None,
    llm_turn_caller: Callable[[list[dict[str, Any]], list[dict[str, Any]], int], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run batch with worker pool, per-case .cache/results/<case_id>.json checkpoints, --resume, and guards."""
    rt = get_runtime_settings()
    croot = cache_dir or CACHE_DIR
    tdir = trace_dir or (CODE_ROOT / "traces")
    ulog = usage_log_path or USAGE_LOG_PATH
    set_usage_log_path(ulog)

    max_workers = workers if workers is not None else rt["max_workers"]
    timeout_limit = case_timeout_s if case_timeout_s is not None else rt["case_timeout_s"]

    with input_csv.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    if limit is not None:
        rows = rows[:limit]
    selected_ids = [r["case_id"] for r in rows]

    # Fail fast on a broken-but-present configuration. A completely empty config is a
    # legitimate deterministic run; a configured model/key that cannot work is a bug.
    live_llm = False
    if llm_turn_caller is None:
        ready = llm_ready("agent")
        looks_configured = bool(ready["provider"] or ready["model"] or ready["key_present"])
        if looks_configured and not ready["ready"]:
            raise AgentConfigError(
                "Agent LLM configuration is present but unusable: " + "; ".join(ready["problems"])
            )
        live_llm = ready["ready"]
    if live_llm:
        # A live LLM run is call-bound, not CPU-bound: extra workers only queue behind
        # the concurrency semaphore and can trip the per-case timeout.
        concurrency = max(1, int(rt["llm_max_concurrent"]))
        max_workers = max(1, min(max_workers, concurrency))
        if case_timeout_s is None:
            timeout_limit = max(timeout_limit, 300.0)

    usage_log_start = ulog.stat().st_size if ulog.exists() else 0
    spend_cap_hit = {"flag": False}

    ckpt_dir = croot / "results"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    tdir.mkdir(parents=True, exist_ok=True)

    results_by_case: dict[str, dict[str, Any]] = {}
    pending_cases: list[str] = []
    resumed_count = 0

    for r in rows:
        cid = r["case_id"]
        cpath = ckpt_dir / f"{cid}.json"
        if resume and cpath.exists():
            try:
                ckpt = json.loads(cpath.read_text(encoding="utf-8"))
                plan = CampaignPlan.model_validate(ckpt["plan"])
                results_by_case[cid] = {
                    "case_id": cid,
                    "plan": plan,
                    "degraded": ckpt.get("degraded", False),
                    "corrections": ckpt.get("corrections", []),
                    "input_tokens": ckpt.get("input_tokens", 0),
                    "output_tokens": ckpt.get("output_tokens", 0),
                    "from_checkpoint": True,
                }
                resumed_count += 1
                continue
            except Exception:
                pass
        pending_cases.append(cid)

    breaker = CircuitBreaker(
        threshold=rt["circuit_breaker_threshold"],
        fallback_model=rt["fallback_model"],
    )
    t_start = time.monotonic()
    failed_and_retried = 0

    def _save_checkpoint(cid: str, res: dict[str, Any]) -> None:
        (ckpt_dir / f"{cid}.json").write_text(
            json.dumps(
                {
                    "case_id": cid,
                    "plan": res["plan"].model_dump(),
                    "degraded": res["degraded"],
                    "corrections": res["corrections"],
                    "input_tokens": res["input_tokens"],
                    "output_tokens": res["output_tokens"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
            newline="\n",
        )

    def _safe_worker(cid: str) -> dict[str, Any]:
        if spend_cap_hit["flag"]:
            res = run_case(
                cid,
                breaker=breaker,
                case_timeout_s=timeout_limit,
                cache_dir=croot,
                trace_dir=tdir,
                verbose=verbose,
                force_deterministic=True,
            )
            res["degraded"] = True
            res["spend_cap_hit"] = True
            _save_checkpoint(cid, res)
            return res
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                res = run_case(
                    cid,
                    llm_turn_caller=llm_turn_caller,
                    breaker=breaker,
                    case_timeout_s=timeout_limit,
                    cache_dir=croot,
                    trace_dir=tdir,
                    verbose=verbose,
                )
                _save_checkpoint(cid, res)
                return res
            except AgentConfigError:
                raise
            except SpendCapExceeded as exc:
                if not spend_cap_hit["flag"]:
                    print(f"[spend cap] LLM calls stopped: {exc}", file=sys.stderr)
                spend_cap_hit["flag"] = True
                with (tdir / f"{cid}.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps({"case_id": cid, "event": "spend_cap", "reason": str(exc)}) + "\n")
                res = run_case(
                    cid,
                    breaker=breaker,
                    case_timeout_s=timeout_limit,
                    cache_dir=croot,
                    trace_dir=tdir,
                    verbose=verbose,
                    force_deterministic=True,
                )
                res["degraded"] = True
                res["spend_cap_hit"] = True
                _save_checkpoint(cid, res)
                return res
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.5)

        # Unrecoverable failure after retry: run deterministic fallback so the row
        # remains schema/allocation-valid without leaking raw error text into output.csv.
        res = run_case(
            cid,
            breaker=breaker,
            case_timeout_s=timeout_limit,
            cache_dir=croot,
            trace_dir=tdir,
            verbose=verbose,
            force_deterministic=True,
        )
        res["degraded"] = True
        res["retried_failed"] = True
        trace_file = Path(res["trace_path"])
        with trace_file.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(
                json.dumps(
                    {
                        "case_id": cid,
                        "event": "worker_exception_fallback",
                        "reason": str(last_exc)[:400],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        _save_checkpoint(cid, res)
        return res

    if pending_cases:
        done_cnt = 0
        deg_cnt = 0
        total_pend = len(pending_cases)
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futs = {pool.submit(_safe_worker, cid): cid for cid in pending_cases}
            for fut in as_completed(futs):
                cid = futs[fut]
                res = fut.result()
                if res.get("retried_failed"):
                    failed_and_retried += 1
                if res.get("degraded"):
                    deg_cnt += 1
                results_by_case[cid] = res
                done_cnt += 1
                if done_cnt % 10 == 0 or done_cnt == total_pend:
                    el = time.monotonic() - t_start
                    rate = el / max(1, done_cnt)
                    eta_s = round(rate * (total_pend - done_cnt), 1)
                    print(
                        f"[progress] {done_cnt}/{total_pend} ({cid}) elapsed={el:.1f}s eta={eta_s}s degraded={deg_cnt}",
                        file=sys.stderr,
                        flush=True,
                    )

    elapsed_s = round(time.monotonic() - t_start, 3)
    ordered_plans = [results_by_case[r["case_id"]]["plan"] for r in rows]
    write_output_csv(ordered_plans, input_csv, output_csv, case_ids=selected_ids)

    # Read only the usage records produced by this run (the log is append-only across runs)
    usage_records: list[dict[str, Any]] = []
    if ulog.exists():
        with ulog.open("r", encoding="utf-8") as f:
            try:
                f.seek(usage_log_start)
            except OSError:
                pass
            for ln in f:
                ln = ln.strip()
                if ln:
                    try:
                        usage_records.append(json.loads(ln))
                    except json.JSONDecodeError:
                        continue
    cost_est = summarize_usage_records(usage_records, total_cases=max(1, len(rows)))
    executed = max(1, len(pending_cases))
    case_secs = [float(v["elapsed_s"]) for v in results_by_case.values() if v.get("elapsed_s")]
    avg_case_s = round(sum(case_secs) / len(case_secs), 3) if case_secs else round(elapsed_s / executed, 3)
    effective_workers = max(1, min(max_workers, rt["llm_max_concurrent"]))
    timing = {
        "measured_cases": len(rows),
        "newly_executed": len(pending_cases),
        "elapsed_s": elapsed_s,
        "avg_s_per_case": avg_case_s,
        "effective_parallel_calls": effective_workers,
        "projected_500_s": round(avg_case_s * 500 / effective_workers, 1),
        "projected_500_minutes": round(avg_case_s * 500 / effective_workers / 60.0, 1),
    }

    guards = check_output_guards(output_csv, input_csv, traces_dir=tdir)

    agent_usage = get_agent_usage_records()
    creative_usage = get_creative_usage_records()
    usage_json = ulog.parent / "usage_summary.json"
    if resumed_count > 0 and limit is None and usage_json.exists():
        try:
            prev_summary = json.loads(usage_json.read_text(encoding="utf-8"))
            pending_set = set(pending_cases)
            prev_agent = [r for r in prev_summary.get("agent_usage", []) if r.get("case_id") not in pending_set]
            prev_creative = [r for r in prev_summary.get("creative_usage", []) if r.get("case_id") not in pending_set]
            agent_usage = prev_agent + agent_usage
            creative_usage = prev_creative + creative_usage
        except (OSError, json.JSONDecodeError):
            pass

    summary = {
        "output_csv": str(output_csv),
        "total_cases": len(rows),
        "resumed_from_checkpoint": resumed_count,
        "newly_executed": len(pending_cases),
        "failed_after_retry_degraded": failed_and_retried,
        "degraded_cases": sum(1 for v in results_by_case.values() if v.get("degraded")),
        "spend_cap_reached": spend_cap_hit["flag"],
        "total_corrections": sum(len(v.get("corrections", [])) for v in results_by_case.values()),
        "elapsed_s": elapsed_s,
        "timing_projection": timing,
        "circuit_breaker": breaker.status(),
        "cost_projection": cost_est,
        "guards": guards,
        "agent_usage": agent_usage,
        "creative_usage": creative_usage,
    }
    usage_json.parent.mkdir(parents=True, exist_ok=True)
    usage_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8", newline="\n")
    return summary


def _print_run_report(summary: dict[str, Any], check_projection: bool) -> int:
    """Print tokens/cost/time per case and the 500-case projection; stop if over budget."""
    cost = summary["cost_projection"]
    timing = summary["timing_projection"]
    report = {
        "output_csv": summary["output_csv"],
        "total_cases": summary["total_cases"],
        "resumed_from_checkpoint": summary["resumed_from_checkpoint"],
        "newly_executed": summary["newly_executed"],
        "degraded_cases": summary["degraded_cases"],
        "spend_cap_reached": summary["spend_cap_reached"],
        "total_corrections": summary["total_corrections"],
        "elapsed_s": summary["elapsed_s"],
        "tokens_per_case": cost["avg_tokens_per_case"],
        "cost_per_case_usd": cost["avg_cost_per_case_usd"],
        "measured_cost_usd": cost["measured_cost_usd"],
        "measured_calls": cost["total_calls"],
        "cached_hits": cost["cached_hits"],
        "projected_500_cost_usd": cost["projected_500_cases"]["estimated_cost_usd"],
        "projected_500_tokens": cost["projected_500_cases"]["estimated_total_tokens"],
        "projected_500_wall_clock_s": timing["projected_500_s"],
        "projected_500_wall_clock_min": timing["projected_500_minutes"],
        "avg_s_per_case": timing["avg_s_per_case"],
        "circuit_breaker": summary["circuit_breaker"],
        "guards_ok": summary["guards"].get("passed"),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if summary["spend_cap_reached"]:
        print(
            "\nSTOPPING LLM CALLS: the provider credit balance or LLM_MAX_SPEND_USD was reached. "
            "Remaining cases used the deterministic fallback, so this run's cost/time projection "
            "is not representative. Smallest change: add about $2 of OpenRouter credit "
            "(projected ~$1.60-$1.85 for 500 cases) and re-run the same 10 cases before the full run.",
            file=sys.stderr,
        )
        return 4
    if check_projection:
        proj_cost = float(cost["projected_500_cases"]["estimated_cost_usd"])
        proj_s = float(timing["projected_500_s"])
        if proj_cost > 25.0 or proj_s > 3 * 3600:
            eff = int(timing["effective_parallel_calls"])
            if eff < 4:
                advice = (
                    f"raise LLM_MAX_CONCURRENT from {eff} to 4 "
                    f"(would be about {proj_s * eff / 4 / 60:.0f} min)"
                )
            else:
                advice = (
                    "lower LLM_MAX_TURNS_PER_CASE "
                    f"(currently {get_runtime_settings()['llm_max_turns']}) or keep LLM_REASONING=off"
                )
            print(
                "\nSTOPPING: projected 500-case cost "
                f"${proj_cost:.2f} and/or wall clock {proj_s / 60:.0f} min exceeds the "
                f"$25 / 3 h limit.\nSmallest change to propose: {advice}. "
                "Re-measure on the same cases before any full run.",
                file=sys.stderr,
            )
            return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    rt = get_runtime_settings()
    parser = argparse.ArgumentParser(description="Run HackerRank Orchestrate marketing campaign agent.")
    parser.add_argument("--case", help="Run a single case_id (e.g. case_01) and print trace/row/comparison.")
    parser.add_argument("--sample", action="store_true", help="Run all 37 sample requests and report 25-tune / 12-held-out match.")
    parser.add_argument("--dry-run", action="store_true", help="Run 10 cases to measure tokens/cost and project 500-case estimate.")
    parser.add_argument("--dry-run-cases", type=int, default=10, help="Number of cases for --dry-run (default 10).")
    parser.add_argument("--input", default=str(DATASET_DIR / "marketing_requests.csv"), help="Input requests CSV path.")
    parser.add_argument("--output", default=None, help="Output CSV path (default output.csv; temporary for --limit/--dry-run).")
    parser.add_argument("--workers", type=int, default=rt["max_workers"], help="Worker pool size (MAX_WORKERS).")
    parser.add_argument("--timeout", type=float, default=rt["case_timeout_s"], help="Per-case timeout seconds.")
    parser.add_argument("--limit", type=int, default=None, help="Optional limit on number of cases.")
    parser.add_argument("--resume", dest="resume", action="store_true", default=True, help="Resume from .cache/results checkpoints.")
    parser.add_argument("--no-resume", dest="resume", action="store_false", help="Ignore existing checkpoints.")
    parser.add_argument("--verbose", action="store_true", help="Print per-turn trace details.")
    parser.add_argument("--cache-dir", default=None, help="Override cache/checkpoint directory (default code/.cache).")
    parser.add_argument("--trace-dir", default=None, help="Override trace directory (default code/traces).")
    args = parser.parse_args(argv)

    if args.output:
        out_path = Path(args.output)
    elif args.dry_run:
        out_path = CACHE_DIR / "dry_run_output.csv"
    elif args.limit is not None:
        out_path = CACHE_DIR / "limit_output.csv"
    else:
        out_path = REPO_ROOT / "output.csv"

    reset_agent_usage_records()
    reset_creative_usage_records()

    if args.case:
        ready = llm_ready("agent")
        if not ready["ready"]:
            print(
                "ERROR: Agent LLM configuration is not usable: " + "; ".join(ready["problems"]),
                file=sys.stderr,
            )
            return 2
        res = run_case(args.case, case_timeout_s=args.timeout, verbose=args.verbose)
        csv_row = plan_to_csv_row(res["plan"])
        print("\n=== TRACE FILE ===")
        print(res["trace_path"])
        if args.verbose:
            print(Path(res["trace_path"]).read_text(encoding="utf-8"))
        print("\n=== FINAL CSV ROW ===")
        print(json.dumps(csv_row, indent=2, ensure_ascii=False))
        cmp = _compare_to_sample(args.case, csv_row)
        if cmp is not None:
            print("\n=== COMPARISON AGAINST sample_output.csv ===")
            print(json.dumps(cmp, indent=2, ensure_ascii=False))
        return 0

    if args.dry_run:
        summary = run_batch(
            input_csv=Path(args.input),
            output_csv=out_path,
            workers=args.workers,
            case_timeout_s=args.timeout,
            limit=args.dry_run_cases,
            resume=args.resume,
            verbose=args.verbose,
            cache_dir=Path(args.cache_dir) if args.cache_dir else None,
            trace_dir=Path(args.trace_dir) if args.trace_dir else None,
        )
        return _print_run_report(summary, check_projection=True)

    if args.sample:
        sample_in = DATASET_DIR / "sample_marketing_requests.csv"
        sample_out = CACHE_DIR / "sample_output_run.csv"
        summary = run_batch(
            input_csv=sample_in,
            output_csv=sample_out,
            workers=args.workers,
            case_timeout_s=args.timeout,
            limit=args.limit,
            resume=args.resume,
            verbose=args.verbose,
            cache_dir=Path(args.cache_dir) if args.cache_dir else None,
            trace_dir=Path(args.trace_dir) if args.trace_dir else None,
        )
        with sample_out.open("r", encoding="utf-8", newline="") as f:
            run_rows = list(csv.DictReader(f))
        diffs = []
        for idx, row in enumerate(run_rows):
            cmp = _compare_to_sample(row["case_id"], row)
            if cmp and (
                not cmp["allocations_exact_match"]
                or not cmp["unallocated_match"]
                or cmp["decision_metrics_matched"].split("/")[0] != cmp["decision_metrics_matched"].split("/")[1]
            ):
                diffs.append({"split": "tune_25" if idx < 25 else "held_out_12", "case_id": row["case_id"], **cmp})
        print(json.dumps({"sample_output_csv": str(sample_out), "total_cases": summary["total_cases"], "tune_25_mismatches": sum(1 for d in diffs if d["split"] == "tune_25"), "held_out_12_mismatches": sum(1 for d in diffs if d["split"] == "held_out_12"), "diffs": diffs, "guards": summary["guards"]}, indent=2, ensure_ascii=False))
        return 0

    summary = run_batch(
        input_csv=Path(args.input),
        output_csv=out_path,
        workers=args.workers,
        case_timeout_s=args.timeout,
        limit=args.limit,
        resume=args.resume,
        verbose=args.verbose,
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
        trace_dir=Path(args.trace_dir) if args.trace_dir else None,
    )
    return _print_run_report(summary, check_projection=args.limit is not None)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AgentConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except SpendCapExceeded as exc:
        print(f"SPEND CAP: {exc}", file=sys.stderr)
        raise SystemExit(4)
