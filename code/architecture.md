# Agent & Evaluator Architecture — HackerRank Orchestrate December 2026

**Status:** Design document only. No solution code implemented yet. Awaiting go-ahead.

**Pre-existing scaffold (preserved):** `config.py`, `tools/` (ledger/db/llm_client/briefs/scopes/performance/limits_ab_video/cli), `metrics.py`, `tests/` (20 passing), `evaluation/` placeholders, `main.py` (0-line stub), `scripts/recon_*.py`, `docs/recon.md`. All untouched.

---

## 1. File structure inside `code/`

```
code/
├── config.py                      # existing: paths, SQLITE_FILES map, dotenv, LLM settings
├── main.py                        # existing (stub): orchestration entry point → output.csv
├── metrics.py                     # existing: deterministic metric aggregation + headroom
├── agent.py                       # NEW: AI agent — tool use, reasoning, plan generation
├── evaluator.py                   # NEW: end-to-end evaluator for traces & constraints
├── usage_tracker.py               # NEW: token/cost accounting → usage_report.md
├── prompts/
│   ├── agent_prompt.md            # NEW: agent system prompt (reasoning + tool-use instructions)
│   └── evaluator_prompt.md        # NEW: evaluator system prompt (verdict rubric)
├── .env.template                  # NEW: model/API configuration template (no secrets)
├── README.md                      # NEW: solution README (setup, run commands, reproducibility)
├── .cache/                        # existing: LLM response cache (disk, keyed by prompt+model)
├── tools/
│   ├── __init__.py                # existing
│   ├── ledger.py                  # existing: EvidenceLedger + ToolContext
│   ├── db.py                      # existing: parameterized read-only SQL, strict as_of
│   ├── llm_client.py              # existing: LLM provider abstraction (gemini/openai/openrouter/anthropic)
│   ├── briefs.py                  # existing: campaign-brief Markdown parsing
│   ├── scopes.py                  # existing: scope listing
│   ├── performance.py             # existing: delivery/outcome queries
│   ├── limits_ab_video.py         # existing: ad limits, AB tests, video segments
│   ├── cli.py                     # existing: per-case CLI
│   ├── creative.py                # NEW: multimodal creative inspection (VLM images/video)
│   └── comparison.py              # NEW: A/B comparison analysis + test proposal
├── tests/
│   ├── conftest.py                # existing
│   ├── test_tools.py              # existing (11 tests)
│   ├── test_metrics.py            # existing (9 + property tests)
│   └── test_agent.py              # NEW: agent unit tests
└── evaluation/
    ├── main.py                    # existing (stub): evaluator entry point
    ├── evaluation.md              # existing (empty): one verdict per scored case_id
    ├── usage_report.md            # existing (empty): token/cost report
    └── checker.py                 # NEW: constraint-compliance audit checks
```

---

## 2. Component design

### 2.1 Data / Evidence tools (zero future-data leakage)

Every tool is parameterized, read-only, and strictly filtered by `case_id`, `campaign_id`, and `as_of`. No record with `reported_on` / `delivery_date` / `effective_on` > `as_of` is ever read.

| Tool | Inputs | SQLite source | `as_of` filter |
|---|---|---|---|
| `get_request(case_id)` | case_id | `marketing_requests.csv` (CSV, not SQLite) | N/A (request carries its own `as_of`) |
| `get_brief(campaign_id)` | campaign_id | `dataset/campaign_briefs/{brand}.md` | N/A (brief is static campaign config) |
| `list_scopes(case_id, as_of)` | case_id, as_of | `case_scopes` | `case_id` + `eligible=1` (+ no future-dated scope activation if present) |
| `list_ads(campaign_id, as_of)` | campaign_id, as_of | `ads` | `campaign_id` match; `ad_source='campaign'` preferred, peer only as benchmark |
| `get_deliveries(scope_ids, ad_ids, as_of)` | scope/ad ids, as_of | `delivery_report` | `delivery_date <= as_of` |
| `get_outcomes(delivery_ids, as_of)` | delivery ids, as_of | `outcome_reports` | `reported_on <= as_of`; NULL `count` + future `settles_on` ⇒ `pending` |
| `get_secondary(delivery_ids, as_of)` | delivery ids, as_of | `secondary_reports` | `reported_on <= as_of`; NULL `numerator` + future `settles_on` ⇒ `pending` |
| `get_ad_limits(scope_id, ad_id, as_of)` | scope/ad ids, as_of | `ad_limits` | `effective_on <= as_of`; `max_spend_usd` and `remaining_capacity` enforced |
| `get_ab_tests(comparison_id, as_of)` | comparison id, as_of | `ab_tests` | `reported_on <= as_of`; arms joined to `delivery_report` by `delivery_id` |
| `get_video_segments(delivery_ids, as_of)` | delivery ids, as_of | `video_segment_metrics` | `reported_on <= as_of` |

Each tool appends to `EvidenceLedger` with `source_id` (e.g., `outcome-report_02`, `scope_110`, `ab-test_01`, `video-segment_02`) and a `detail` string, feeding `evidence_refs_json`.

### 2.2 Multimodal creative inspection (VLM)

Triggered when the agent decides creative quality/messaging could change the budget recommendation (e.g., CTA wording, video opening scene, image detail).

- `inspect_creative(ad_id, media_path)` — VLM receives the image/video referenced by `ads.media_path` and returns: copy text, CTA label, visual elements, notable timestamps, a one-line creative assessment, and a `source_id` citation (`video-segment_XX` or the media path).
- `inspect_video_segment(delivery_id, segment_start_ms, segment_end_ms)` — VLM inspects frames at the timestamp bounds from `video_segment_metrics.sqlite`; combines with `playbacks_at_start/end` and `cta_clicks` to judge whether a creative edit (e.g., "open with product demo") is supported.
- Results flow into `creative_recommendations_json` (`element`, `proposed_change`, `reference` timestamp, `reason`, `source_id`) and `evidence_refs_json`.

VLM is used **only** for interpretation/rationale drafting, never for computing metric values. All numeric claims come from the deterministic tools.

### 2.3 A/B comparison & test proposal logic

**Completed test exists (`ab_tests.sqlite`, reported by `as_of`):**
- Join `comparison_id → arm_id → delivery_id → delivery_report → outcome_reports → secondary_reports`.
- Pool spend + qualifying outcomes per arm (never ratio-average).
- Report `status: "analyzed"`, `arms`, `varied`, `held_fixed`, `finding` (primary + secondary per arm, which arms met the secondary limit, pending results), plus `spend_usd` and qualifying-outcome counts behind cost-per-outcome.
- Cite `comparison_id` and each arm's `delivery_id` in `evidence_refs_json`.

**No completed test but evidence insufficient:**
- `status: "proposed"`, `comparison_id: null`, short arm names, `varied` / `held_fixed` as string lists.
- `decision_rule`: the specific primary + secondary result that would flip the recommendation.
- `estimated_cost_usd` (both arms + any one-time fees), `available_for_test_usd` (budget left after rollout), `fits_budget`, `fits_deadline` (only when the request gives a result date; includes delivery + reporting time), sample sizes and timing when they affect feasibility.
- Test cost is reported in `comparisons_json`, **not** subtracted from `unallocated_budget_usd` (rollout allocations only).

### 2.4 Deterministic verification layer

Runs after the agent proposes a plan, before CSV emission:

1. **Eligibility:** every allocation's `(ad_id, scope_id)` must be `eligible=1` in `case_scopes` for that `case_id`; ineligible scopes excluded.
2. **Spend caps:** allocation ≤ scope `max_spend_usd` and ≤ ad `ad_limits.max_spend_usd` / `remaining_capacity` (converted to USD via observed cost-per-outcome where available, else left unbounded rather than invented).
3. **Secondary protection:** for every funded `(ad, scope)`, secondary `meets_limit` must be `true` (or `null` only when evidence is genuinely unavailable and the plan does not depend on it); a `false` secondary blocks funding.
4. **Budget reconciliation:** `sum(allocations_json[].allocation_usd) + unallocated_budget_usd == budget_usd` (exact, within 1e-6).
5. **JSON/CSV formatting:** `[]` for empty arrays, `null` for pending/undefined, `0` for measured zero, compact single-line JSON, exact 8-column header, UTF-8 + LF.
6. Any violation → plan rejected, budget left unallocated, rationale explains why.

### 2.5 Agent flow (`code/main.py` / `agent.py`)

For each of the 500 scored `case_id`s:

1. Load request; read `budget_usd`, `objective`, `success_event`, `secondary_metric`, `secondary_operator`, `secondary_limit_pct`, `as_of`, `decision_deadline`.
2. Load brief via `campaign_id`; extract primary metric definition, qualifying outcome, attribution windows, budget total, testing allowance, deadline.
3. Retrieve eligible scopes, ads, deliveries, outcomes, secondary reports, ad limits, AB tests, video segments — all `as_of`-filtered.
4. Compute pooled metrics per (ad, scope): spend, impressions, clicks, funnel stages, qualifying outcomes; primary metric per objective formula (`cost_per_outcome`, `net_value` with signed contribution terms / incentive subtraction, `max_confirmed_outcomes`); secondary rate + limit check; status (`confirmed`/`pending`/`unavailable`/`partial_window`/`projected`).
5. If creative could change the call → VLM inspection; record in `creative_recommendations_json`.
6. If completed AB test relevant → analyze it; else propose a concrete next test.
7. Allocate greedily by objective within caps; compute `unallocated_budget_usd`.
8. Run deterministic verification layer; on failure, zero out allocations and explain.
9. Emit all seven columns; LLM drafts `rationale` from the evidence ledger (seeded, cached prompt).

### 2.6 End-to-end evaluator (`code/evaluation/`)

For each scored `case_id`, one verdict row in `evaluation/evaluation.md`:

| Check | What it verifies |
|---|---|
| Evidence | Agent retrieved brief + records from the correct scope/case; only `reported_on <= as_of` used; no future leakage |
| Reasoning | Metrics recomputed independently match agent's `decision_metrics_json`; creative claims cite real copy/CTA/timestamps; proposed test design answers the client question with cost + timing |
| Decision | Eligible ads/placements only; scope + ad caps respected; secondary limit honored (`meets_limit`); budget reconciles exactly; `unallocated_budget_usd` consistent |
| Trace | Evidence citations in `evidence_refs_json` map to real `source_id`s; rationale follows from cited evidence |

Verdict: `PASS` / `FAIL` with reason and relevant steps.

`evaluation/usage_report.md`: model providers + names, call counts, input/output tokens, total tokens, average tokens per request, estimated total cost, estimated cost per request, per-model breakdown + overall totals. Sourced from `usage_tracker.py` instrumentation of every LLM call in the full run that produced the submitted `output.csv`.

---

## 3. Model / API configuration template (`.env.template`)

No real keys are committed. The participant fills `.env` locally.

```ini
# LLM provider selection: gemini | openai | openrouter | anthropic
LLM_PROVIDER=gemini

# Model used by the agent for reasoning / rationale drafting
LLM_AGENT_MODEL=gemini-1.5-pro

# Model used by the evaluator for trace auditing
LLM_EVAL_MODEL=gemini-1.5-pro

# Fallback single-model setting (used if role-specific vars are absent)
LLM_MODEL=gemini-1.5-pro

# API keys (fill in locally; never commit)
GEMINI_API_KEY=your-gemini-key-here
OPENAI_API_KEY=your-openai-key-here
OPENROUTER_API_KEY=your-openrouter-key-here
ANTHROPIC_API_KEY=your-anthropic-key-here

# Base URL (OpenRouter default; OpenAI official otherwise)
OPENAI_BASE_URL=https://openrouter.ai/api/v1

# Caching / concurrency
LLM_CACHE_ENABLED=true
LLM_MAX_CONCURRENT=4
LLM_TEMPERATURE=0.2
```

Configuration resolution (in `config.py`, already present): provider auto-detected from available key if `LLM_PROVIDER` unset; model resolved as `LLM_{ROLE}_MODEL` > `LLM_MODEL` > default; all LLM calls are cached to `code/.cache/` keyed by prompt + model + temperature for reproducibility.

---

## 4. Reproducibility & nondeterminism notes (for README)

- Deterministic path: SQL retrieval + metric pooling + verification layer are fully deterministic given the same inputs and `as_of`.
- LLM path: rationale drafting and VLM creative inspection are model-dependent; temperature pinned to 0.2, prompts cached to disk; note in README that rationale wording may vary across runs while allocations/metrics do not.
- If no API key is present, the agent degrades gracefully: deterministic allocation + rule-based rationale (no VLM), still producing a valid `output.csv`.

---

## 5. Implementation order (after go-ahead)

1. `tools/creative.py` + `tools/comparison.py` (new tools)
2. `agent.py` + wiring into `main.py` (end-to-end run → `output.csv`)
3. `evaluation/checker.py` + `evaluator.py` + wiring into `evaluation/main.py`
4. `usage_tracker.py` instrumentation + `usage_report.md`
5. `tests/test_agent.py`; run full `pytest`
6. `prompts/agent_prompt.md`, `prompts/evaluator_prompt.md`, `.env.template`, `README.md`
7. Full run → `output.csv` (500 rows); evaluator → `evaluation/evaluation.md` (500 verdicts) + `evaluation/usage_report.md`
8. Package `code.zip`, `output.csv`, `chat_transcript.zip` per `SUBMISSION.md`

---

## 6. Open questions before implementation

- Confirm LLM provider/model preference and whether an API key will be supplied (affects whether VLM path is live or degraded).
- Confirm whether `net_value` contribution terms (e.g., `$22/unit for ad_09`) are always embedded in the request `question` text or sometimes in the brief; affects the prose-extraction tool.
- Confirm whether `sample_output.csv` should be used as a hard accuracy gate (the prior run achieved 270/270 metric-pair matches on the 37 samples).

**Awaiting go-ahead to implement.**
