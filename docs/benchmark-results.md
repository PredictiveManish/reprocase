# Benchmark results

Generated 2026-12-20T07:25:44.026242+00:00 by `tests/benchmark/run_benchmark.py`.

180 runs (9 scenarios x 2 builds x 10 repetitions) in 0.82s on Python 3.12.16, Linux-6.18.0-agentenv-nestedvirt-x86_64-with-glibc2.36.

## Headline metrics

| Metric | Value |
|---|---|
| Detection recall | 100.00% |
| False-positive rate (clean runs) | 0.00% |
| Root-cause identification accuracy | 100.00% |
| Evidence coverage | 100.00% |
| Replay success rate (mocked) | 100.00% |
| Regression test correctness | 100.00% |
| Median time to diagnosis | 1.15 ms |
| p90 time to diagnosis | 1.42 ms |

## Per scenario

| Scenario | Recall | Ground-truth category | Identified cause | Status | Confidence | Failures/run (blocking) |
|---|---|---|---|---|---|---|
| wrong_transaction | 100% | failed_assertion | lookup_transaction | suspected | 0.66 | 1 (1) |
| tool_timeout | 100% | tool_timeout | lookup_transaction | suspected | 0.70 | 3 (3) |
| malformed_response | 100% | invalid_output_schema | lookup_transaction | suspected | 0.66 | 4 (4) |
| invalid_eligibility | 100% | invalid_output_schema | check_eligibility | suspected | 0.65 | 1 (1) |
| missing_tool | 100% | missing_expected_tool_call, unexpected_state_transition | check_eligibility | suspected | 0.66 | 2 (2) |
| incorrect_final_response | 100% | failed_assertion | final_response | suspected | 0.65 | 1 (1) |
| duplicate_tool | 100% | repeated_retries | process_refund | suspected | 0.70 | 1 (1) |

## Clean runs (false positives)

40 clean runs, 0 with at least one reported failure. Clean runs include a correctly refused refund (transaction 102), which produces a trace that looks like the wrong-transaction failure but is correct.

## Fixed build

The fixed build (v2) still reports failures on three scenarios. These are **not** false positives: the injected tool-payload fault is still present in those traces, and the fixed agent handles it safely. The table separates failures that blocked the task from transient errors the agent retried past (reported at `info` severity).

| Scenario | Runs | Blocking failures | Transient (recovered) |
|---|---|---|---|
| tool_timeout | 10 | — | tool_timeout |
| malformed_response | 10 | failed_assertion, invalid_output_schema | — |
| invalid_eligibility | 10 | invalid_output_schema | — |

## Replay

- Mocked replays attempted: 70
- Incomplete replays (missing recorded input): 0
- Argument divergences observed: 0
- Real side effects executed during replay: **0** (counted by instrumenting the real `process_refund`)

## Regression tests

| Scenario | Test | Assertions | Fails on v1 | Passes on v2 | Correct |
|---|---|---|---|---|---|
| wrong_transaction | test_lookup_transaction | tool_arg_equals, run_status | True | True | True |
| tool_timeout | test_lookup_transaction | tool_called, run_status | True | True | True |
| malformed_response | test_final_response | output_contains, run_status | True | True | True |
| invalid_eligibility | test_check_eligibility | tool_not_called | True | True | True |
| missing_tool | test_process_refund | tool_before, run_status | True | True | True |
| incorrect_final_response | test_final_response | output_contains, run_status | True | True | True |
| duplicate_tool | test_process_refund | tool_call_count, run_status | True | True | True |

## Instrumentation overhead

Measured over 200 runs of a deliberately trivial 2-span workload, median of 5 trials: **0.1098 ms per run**, 0.0549 ms per span, including the redaction pass and the JSONL write.

The workload does no real work, so this is the worst case for a *relative* overhead figure (74% of a near-empty run). Against an agent that calls a model or a database, the absolute figure above is what matters.

## How to read this

- The sample agent is deterministic, so repetition measures analysis stability and timing, not behavioural variance. Per-scenario `deterministic` in the JSON records whether every repetition produced the same failure set.
- Recall counts a scenario as detected only when the ground-truth category is reported on the ground-truth operation. Cascading failures are reported separately as failures/run.
- These numbers describe *this* benchmark (one small agent, nine scenarios). They are not a claim about arbitrary agents.
- **Overfitting caveat.** The rule set and the sample agent were developed together, so recall here measures whether the engine finds faults it was designed to express, not whether it generalises. Two controls limit the self-congratulation: a clean run that *looks* like a failure (a correctly refused refund) and a fixed build for every scenario. Both stay quiet.
- **Recall is bounded by contract coverage, not by the rule engine.** A defect that no assertion expresses is invisible. Example: if the agent refunds 2400 but the response states 2450, nothing in the trace contradicts the contract, and no rule fires. The fix is a contract assertion tying `process_refund.amount` to the expected value, not a cleverer detector.
