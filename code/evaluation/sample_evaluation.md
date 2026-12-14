# Sample Evaluation Report (37 Sample Cases)

## Summary

- Total cases evaluated: **37**
- `PASS`: **0**
- `PASS_WITH_NOTES`: **35**
- `FAIL`: **2**
- Degraded fallbacks: **0**
- Cases with metric post-check corrections: **0**

## Failure Categories & Agent Improvements Driven

| Failure Category | Count | Agent Improvement |
| --- | ---: | --- |
| `reasoning.creative_unsupported` | 2 | Gate creative references through verify_creative_reference and VLM hash cache. |

## Sample Benchmark Comparison

- Cases compared: **37**
- Exact allocation matches: **37/37** (mean Jaccard: `1.0`)
- Primary/secondary metric matches: **270/270**
- Comparison ID exact matches: **2/2**
- Mean evidence `source_id` Jaccard: `1.0`
- Rationale LLM-judge supported: **0/0**

## Evaluator Fixture Self-Tests

- Passed: **6/6**

| Fixture | Expected | Actual | Failing Checks | Pass |
| --- | --- | --- | --- | --- |
| `good_case_01.json` | `PASS` | `PASS` | — | True |
| `bad_over_budget.json` | `FAIL` | `FAIL` | decision.exceeds_headroom:ad_12@scope_110(90.0>55.0), decision.exceeds_scope_cap:scope_110(90.0>70.0), decision.over_budget:200.0>180.0 | True |
| `bad_post_cutoff_evidence.json` | `FAIL` | `FAIL` | evidence.post_cutoff:secondary-report_05 reported_on=2026-06-08 > 2026-06-05 | True |
| `bad_ineligible_scope.json` | `FAIL` | `FAIL` | decision.ineligible_scope:scope_50, decision.exceeds_headroom:ad_06@scope_50(50.0>0.0) | True |
| `bad_wrong_metric.json` | `FAIL` | `FAIL` | reasoning.metric_mismatch:ad_13@scope_110.primary(99.0/confirmed!=6.0/confirmed) | True |
| `bad_unsupported_creative.json` | `FAIL` | `FAIL` | reasoning.creative_unsupported:ad_13:creative_evidence is 'limited' for ad_13; reference '00:45–00:50' not in copy/CTA/segments, reasoning.judge_creative_unsupported:Timestamp 00:45–00:50 and green barista apron are not in creative. | True |

## Per-Case Verdicts

| `case_id` | Verdict | Reason | Failing Checks | Trace Steps | Degraded | Metric Corrections |
| --- | --- | --- | --- | --- | --- | ---: |
| `case_01` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv; reasoning.judge_unavailable | — | `{}` | False | 0 |
| `case_02` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_03` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_04` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_05` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_06` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_07` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_08` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_09` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_10` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_11` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_12` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_13` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_14` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_15` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_16` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_17` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_18` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_19` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_20` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_21` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_22` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_23` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_24` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_25` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_26` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_27` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_28` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_29` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_30` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv; reasoning.creative_missing_reference:ad_137; reasoning.judge_unavailable | — | `{}` | False | 0 |
| `case_31` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_32` | `FAIL` | reasoning.creative_unsupported:ad_102:creative_evidence is 'limited' for ad_102; reference 'The winning still shows one Da Hong Pao oolong cup.' not in copy/CTA/segments | reasoning.creative_unsupported:ad_102:creative_evidence is 'limited' for ad_102; reference 'The winning still shows one Da Hong Pao oolong cup.' not in copy/CTA/segments | `{}` | False | 0 |
| `case_33` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv; reasoning.creative_missing_reference:ad_85; reasoning.judge_unavailable | — | `{}` | False | 0 |
| `case_34` | `FAIL` | reasoning.creative_unsupported:ad_13:creative_evidence is 'limited' for ad_13; reference '00:04–00:07.8' not in copy/CTA/segments | reasoning.creative_unsupported:ad_13:creative_evidence is 'limited' for ad_13; reference '00:04–00:07.8' not in copy/CTA/segments | `{}` | False | 0 |
| `case_35` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv | — | `{}` | False | 0 |
| `case_636` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv; reasoning.judge_unavailable | — | `{}` | False | 0 |
| `case_637` | `PASS_WITH_NOTES` | evidence.no_trace_file_standalone_csv; reasoning.judge_unavailable | — | `{}` | False | 0 |
