# Are the Campaigns Working? — Solution Documentation

Hybrid marketing-decision agent, multimodal creative analyzer, deterministic metric/constraint engine, and three-layer evaluator for **HackerRank Orchestrate · December 2026**.

## 1. Problem Overview

Across **30 client campaigns** (**500** scored requests in `dataset/marketing_requests.csv`, calibrated against **37** worked samples in `dataset/sample_output.csv`), this system recommends which ad variants to fund, in which eligible scopes/placements, and for what USD amounts—while:

- Protecting each client's secondary metric limit (e.g., `seven_day_uninstall_rate <= 10%`)
- Respecting the per-request `as_of` reporting cutoff (zero future-data leakage)
- Respecting scope caps (`case_scopes.max_spend_usd`) and per-ad limits (`ad_limits.max_spend_usd` / `remaining_capacity`)
- Leaving unsupported or cap-constrained spend unallocated (`unallocated_budget_usd = budget_usd - sum(allocations)`)
- Citing verified `source_id`s for every claim (`evidence_refs_json`)
- Analyzing completed A/B tests and proposing controlled follow-up tests or creative edits when warranted (`comparisons_json`, `creative_recommendations_json`)

---

## 2. File Structure Inside `code/`

```text
code/
├── main.py                    # CLI entry point: single case, --sample, --dry-run, and 500-case batch
├── agent.py                   # Bounded LLM tool-calling loop, circuit breaker, 429/5xx/402 handling, deterministic fallback
├── metrics.py                 # Deterministic count/spend pooling, primary/secondary statuses, allocation_headroom
├── allocator.py               # propose_allocation constraint checker + reconcile_decision_metrics post-check
├── creative.py                # VLM image/video inspection (frame extraction, SHA-256 hash cache, rule fallback)
├── output_writer.py           # Exact 8-column CSV writer (UTF-8, LF, compact single-line JSON)
├── schemas.py                 # Pydantic models matching dataset/output_json.md + plan_to_csv_row
├── config.py                  # Paths, SQLITE_FILES map, dotenv, strict LLM_<ROLE>_MODEL slug resolution
├── guards.py                  # Output CSV guard checks (repeated patterns, degraded rows, unallocated==budget rate)
├── usage_logger.py            # Thread-safe JSONL usage logger, LLM_MAX_SPEND_USD cap, 500-case cost estimator
├── requirements.txt           # pip install -r code/requirements.txt
├── .env.example / .env.template
├── README.md                  # This file
├── prompts/                   # agent_system.md, agent_prompt.md, evaluator_prompt.md, judge_rubric.md
├── tools/                     # EvidenceLedger, SQLite retrieval tools, creative.py, comparison.py, validator.py
├── evaluation/                # verifier.py, judge.py, main.py, fixtures/, evaluation.md, usage_report.md
├── tests/                     # Unit, metric, agent, safety, evaluation, and guard pytest suites
└── traces/                    # Per-case agent traces (<case_id>.jsonl)
```

---

## 3. What the LLM Actually Does (Hybrid Architecture)

- **Deterministic Tool & Math Core (`tools/`, `metrics.py`, `allocator.py`)**: All SQLite queries (`as_of`-filtered), count/spend pooling, secondary-limit checks, headroom bounds (`scope_cap`, `ad_cap`, `remaining_capacity`, `budget`), and budget reconciliation are computed deterministically in Python—never left to freehand LLM arithmetic.
- **Agent Reasoning (`agent.py`, `prompts/agent_system.md`)**: Calls tools (`get_case_bundle`, `get_request`, `get_brief`, `list_scopes`, `get_deliveries`, `get_outcomes`, `get_secondary`, `get_limits`, `get_ab_tests`, `get_peers`, `describe_creative`, `find_creative_moment`, `propose_allocation`) in a bounded loop (`LLM_MAX_TURNS_PER_CASE`, default `12` in `config.py`, `4` in `.env`) and emits the structured `CampaignPlan` JSON. On validation failure, the agent gets 1 repair retry before routing to `_build_degraded_plan`. `reconcile_decision_metrics` post-checks every number against `compute_case_metrics` and overwrites any drift.
- **Vision / Creative (`creative.py`, `tools/creative.py`)**: `describe` / `find_moment` inspect ad images and extracted video frames via the configured VLM, cached by file/frame SHA-256 under `code/.cache/creative/`. Without VLM availability, `creative.py` sets `creative_evidence="limited"` and uses copy + `video_segment_metrics` only.
- **Independent Evaluator Judge (`evaluation/judge.py`)**: Uses `LLM_EVAL_MODEL` via `prompts/judge_rubric.md` (cached under `code/.cache/judge/`) to audit creative claims and rationale support alongside the deterministic 3-layer `verifier.py` checks.
- **Deterministic Fallback**: If no LLM is configured (`allow_llm=False` / empty `.env`) or if HTTP `402` / `LLM_MAX_SPEND_USD` triggers `SpendCapExceeded`, remaining cases fall back to `_build_deterministic_plan` (zero LLM calls). Broken-but-present configs (invalid model slug / display name / bad key) fail fast with exit code `2`.

---

## 4. Setup & Configured Model IDs

**Requirements**: Python 3.11+

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r code/requirements.txt
Copy-Item code/.env.example .env
# Populate .env with your provider key and model slugs (never commit or zip .env)
```

Model resolution in `code/config.py` prefers `LLM_<ROLE>_MODEL` (falling back to legacy `AGENT_MODEL` / `EVAL_MODEL` / `VLM_MODEL` / `LLM_MODEL`) and rejects display names or missing `vendor/` prefixes on OpenRouter/OpenAI/Anthropic:

| Variable | Configured Value / Purpose |
|---|---|
| `LLM_PROVIDER` | `gemini` (Google AI Studio; also supports `openrouter`, `openai`, `anthropic`) |
| `GEMINI_API_KEY` | Google AI Studio API key (kept only in git-ignored `.env`) |
| `LLM_AGENT_MODEL` | `gemini-3.1-flash-lite` (agent tool-calling & plan synthesis) |
| `LLM_VISION_MODEL` | `gemini-3.1-flash-lite` (creative image/video inspection) |
| `LLM_EVAL_MODEL` | `gemini-3.1-flash-lite` (independent evaluator LLM-judge) |
| `FALLBACK_MODEL` | `gemini-3.1-flash-lite` (circuit-breaker fallback model) |
| `LLM_MAX_CONCURRENT` | `2` (global semaphore across agent/VLM; batch workers capped to this) |
| `LLM_MAX_OUTPUT_TOKENS` | `4000` (bounded completion length) |
| `LLM_MAX_TURNS_PER_CASE` | `4` (bounded turns per case; `config.py` default `12`) |
| `LLM_REASONING` | `off` (reasoning tokens disabled by default) |
| `LLM_MAX_SPEND_USD` | `10` (hard cumulative spend stop in `usage_logger.py`) |

---

## 5. One Command to Reproduce `output.csv`

From the repository root (with `dataset/` intact and `.env` configured):

```powershell
python code/main.py --no-resume
```

(Pass `--resume` to continue from `code/.cache/results/<case_id>.json` checkpoints.)

This reads all **500** scored requests from `dataset/marketing_requests.csv` and writes `output.csv` at the repository root with the exact 8-column header:

```text
case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,comparisons_json,evidence_refs_json,rationale
```

### Additional Commands

| Purpose | Command |
|---|---|
| Sample benchmark (25 tune / 12 held-out) | `python code/main.py --sample` |
| Dry-run 10-case cost & time projection | `python code/main.py --dry-run` |
| Single case with verbose trace | `python code/main.py --case case_01 --verbose` |
| Validate `output.csv` against schema & DB | `python scripts/validate_output.py --output output.csv` |
| Evaluate all 500 cases (`evaluation.md` + `usage_report.md`) | `python code/evaluation/main.py` |
| Evaluate 37 sample cases + self-tests | `python code/evaluation/main.py --sample` |
| Run unit, safety, evaluation, and guard tests | `python -m pytest code/tests -q` |

---

## 6. How the Agent Uses A/B Comparisons

- **Completed tests (`ab_tests.sqlite`, `reported_on <= as_of`)**: Emits `status: "analyzed"` with the recorded `comparison_id` and `arms`, pools spend and outcomes per arm (never ratio-averaged), checks secondary metric limits on each arm, states `varied` and `held_fixed`, and only attributes causality to an individual element when all other variables were held fixed.
- **Proposed tests (`status: "proposed"`, `comparison_id: null`)**: Defines `arms`, `varied`, `held_fixed`, and a `decision_rule` naming both primary and secondary criteria. When test pricing is given in the request, records `estimated_cost_usd`, `available_for_test_usd` (`== unallocated_budget_usd`), and `fits_budget` (without deducting test cost from `unallocated_budget_usd`); when a deadline is given, computes `fits_deadline` including delivery + reporting windows.
- **Peer benchmarks (`get_peers`)**: Used only when `comparability_status == "comparable"` (matching goal, audience/language, market/channel, and measurement window).

---

## 7. How the Evaluator Reviews Decisions

`code/evaluation/main.py` runs `verifier.py` (3 deterministic layers) plus `judge.py`:
1. **Evidence**: Verifies tool retrieval coverage in `code/traces/<case_id>.jsonl`, checks every `evidence_refs_json` `source_id` exists in SQLite and the case's `EvidenceLedger`, and enforces `delivery_date / reported_on / effective_on <= as_of`.
2. **Reasoning**: Independently recomputes `compute_case_metrics` and compares every primary/secondary value, status, and `meets_limit`; validates A/B arms and proposed `decision_rule` + test budget math; checks creative references with `verify_creative_reference` and calls `LLM_EVAL_MODEL` to audit creative claims and rationales.
3. **Decision**: Enforces scope eligibility, `allocation_headroom` caps, scope spend caps, secondary-limit pass (`meets_limit == true`), positive `net_value`, and exact budget reconciliation (`budget_usd - sum(allocations)`).

Outputs `code/evaluation/evaluation.md` (`PASS` / `PASS_WITH_NOTES` / `FAIL` per `case_id`) and `code/evaluation/usage_report.md`.

---

## 8. Nondeterminism, Cost, and Known Limitations

### Nondeterminism & Reproducibility
- Hosted LLM/VLM calls at `temperature=0.0` can still vary slightly in tool-call sequence and prose on uncached runs.
- SHA-256 disk caches (`code/.cache/agent`, `code/.cache/creative`, `code/.cache/judge`), per-case checkpoints (`code/.cache/results/`), and `reconcile_decision_metrics` keep numbers and budgets deterministic across re-runs.

### Cost & Actual Run Status
- **Live Gemini run (`python code/main.py --no-resume` + `--resume` for `case_44`, `gemini-3.1-flash-lite`)**: `10` cases completed live multi-turn LLM reasoning (`46` agent calls, `10` cached hits, `162,228` input / `10,634` output tokens) while Google AI Studio free-tier `429` rate limits routed the remaining `490` cases through `_build_deterministic_plan` (`guards_ok: true`, `0` `"Worker exception"` / `"HTTP 429"` rows in `output.csv`).
- **Live Gemini evaluation (`python code/evaluation/main.py`, `gemini-3.1-flash-lite`)**: Audited all `500` cases and traces with VLM + LLM-judge (`401` combined logged model calls, `359` cache hits, `171,662` input / `10,785` output = `182,447` total tokens, `364.89` tokens/request, `$0.00` free tier billed / `$0.078459` estimated at `_DEFAULT_PRICING_PER_1M` `$0.30/$2.50` per 1M tokens).
- **Evaluation verdicts in `evaluation/evaluation.md`**: `0 PASS`, `2 PASS_WITH_NOTES` (`case_36`, `case_44`), `498 FAIL` — driven by `evidence.trace_missing_*` (`498` cases: `verifier.py` doesn't accept `get_case_bundle` in place of individual tool names, and circuit-breaker fallback didn't emit individual `tool_result` trace rows), `reasoning.judge_creative_unsupported` (`121` checks: `_rule_based_creative` generic CTA strings flagged by the Gemini judge), and `reasoning.metric_mismatch` (`8` checks).

### Known Limitations
- **Free-tier RPM/RPD caps**: Google AI Studio free tier rate-limits high-throughput batches (`gemini-3.6-flash` capped at `20` RPD; `gemini-3.1-flash-lite` hits `429` under burst batch load), causing `490/500` cases to fall back to deterministic plans.
- **Evaluator & validator failure clusters**: `verifier.py` (`get_case_bundle` coverage + fallback trace logging), `_rule_based_creative` generic CTA recommendations (`121` judge failures and `validate_output.py` missing-`reference` errors across cached fallback rows), and `net_value` prose overrides in cached fallback cases remain open for a follow-up full re-run if needed.
- **Prose request constraints**: `max_confirmed_outcomes` single-block / "at most one" prose constraints and `net_value` requests lacking an explicit unit value in CSV/DB/prose rely on conservative unallocated fallback or LLM extraction.

---

## 9. Submission Packaging

Build `code.zip` directly from `code/` using Python `zipfile` with forward-slash arcnames (excluding `__pycache__/`, `.cache/`, `.venv/`, `.env`, `dataset/`, and nested `.zip` files; keeping `traces/`, `evaluation/evaluation.md`, and `evaluation/usage_report.md`):

- `code.zip` — runnable solution, `traces/`, `evaluation/evaluation.md`, `evaluation/usage_report.md`
- `output.csv` — 500 scored campaign plans at repo root
- `chat_transcript.zip` — `log.txt` and `agent-trace.zip` at the root of the archive
