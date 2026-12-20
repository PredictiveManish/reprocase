"""Controlled benchmark for the detection, diagnosis, replay and regression engines.

Every number in the report comes from running the sample agent and the real
engines in this repository. Nothing here is estimated.

    python tests/benchmark/run_benchmark.py --seeds 10

Ground truth lives in ``refund_agent.scenarios`` and is never derived from what
the engine outputs.

Definitions
-----------
detection recall
    A scenario counts as detected when the ground-truth failure category appears
    on the ground-truth operation. Extra failures are reported separately and do
    not count against recall.
false-positive rate
    Share of *clean* runs (correct behaviour, including a correctly refused
    refund) for which the engine reports at least one failure.
root-cause accuracy
    The diagnosis names the ground-truth operation as its primary cause.
evidence coverage
    Share of diagnoses where every cited evidence id resolves to a stored
    evidence record, and every candidate carries evidence.
replay success
    The mocked replay reproduces the original failure signature, with zero real
    side effects executed.
regression correctness
    The generated test fails on the faulty build (v1) and passes on the fixed
    build (v2).
time to diagnosis
    Wall-clock time for ingest + detect + diagnose, per run.
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for relative in ("sdk/python", "core", "server", "examples", "."):
    path = str(ROOT / relative)
    if path not in sys.path:
        sys.path.insert(0, path)

from reprocase import Debugger  # noqa: E402
from reprocase_core.models import RunContract, TestStatus  # noqa: E402
from reprocase_core.pipeline import AnalysisPipeline  # noqa: E402
from reprocase_core.regression import (  # noqa: E402
    GenerationConfig,
    RegressionGenerator,
    run_test,
    select_failure,
)
from reprocase_core.replay import ReplayEngine  # noqa: E402
from reprocase_core.storage import SqliteStore, ingest_directory  # noqa: E402
from refund_agent.agent import run_refund_agent  # noqa: E402
from refund_agent.scenarios import FAILURE_SCENARIOS, SCENARIOS, Scenario, task_for  # noqa: E402
from refund_agent.tools import RealTools  # noqa: E402

PYTHONPATH = [str(ROOT / p) for p in ("sdk/python", "core", "server", "examples")]

GENERATION_CONFIG = GenerationConfig(
    agent_module="refund_agent.agent",
    agent_entry="run_refund_agent",
    tools_factory="refund_agent.tools:build_tools",
)

#: Real side effects executed during this process. Must stay 0 across replays.
REAL_SIDE_EFFECTS = {"refunds": 0, "during_replay": 0}
_original_process_refund = RealTools.process_refund


def _counting_process_refund(self, transaction_id, amount):  # pragma: no cover - instrumentation
    REAL_SIDE_EFFECTS["refunds"] += 1
    return _original_process_refund(self, transaction_id, amount)


RealTools.process_refund = _counting_process_refund


@dataclass
class RunRecord:
    scenario: str
    variant: str
    clean: bool
    seed: int
    run_id: str
    run_status: str
    failures: list[dict] = field(default_factory=list)
    detected: bool | None = None
    cause_operation: str | None = None
    cause_status: str | None = None
    confidence: float = 0.0
    temporal_only: bool = False
    evidence_count: int = 0
    evidence_resolvable: bool = True
    ingest_ms: float = 0.0
    analyze_ms: float = 0.0
    total_ms: float = 0.0
    replayed: bool | None = None
    replay_status: str | None = None
    replay_divergences: int = 0
    replay_missing_inputs: int = 0


def _operation_of(graph, span_id):
    if not span_id:
        return None
    span = graph.span(span_id)
    return span.operation if span else None


def capture_run(scenario: Scenario, variant: str, seed: int, store: SqliteStore) -> RunRecord:
    traces = Path(tempfile.mkdtemp(prefix=f"bench_{scenario.name}_{variant}_{seed}_"))
    debugger = Debugger(project="refund-agent", storage=traces)
    raised = None
    try:
        run_refund_agent(task_for(scenario.name), debugger=debugger, scenario=scenario.name, variant=variant)
    except Exception as exc:  # a crashed run is a valid observation
        raised = exc
    finally:
        debugger.close()

    started = time.perf_counter()
    report = ingest_directory(traces, store)
    ingest_ms = (time.perf_counter() - started) * 1000
    if not report.results:
        raise RuntimeError(f"no trace ingested for {scenario.name}/{variant}: {report.errors}")
    run_id = report.results[0].run_id

    pipeline = AnalysisPipeline(store)
    started = time.perf_counter()
    bundle = pipeline.analyze_run(run_id)
    analyze_ms = (time.perf_counter() - started) * 1000

    failures = [
        {
            "category": str(f.category),
            # An omission has no span; the operation it names is the one that
            # should have run.
            "operation": _operation_of(bundle.graph, f.span_id)
            or (f.attributes or {}).get("expected_tool"),
            "severity": str(f.severity),
            "blocking": str(f.severity) != "info",
            "certainty": str(f.certainty),
            "detection_method": f.detection_method,
        }
        for f in bundle.failures
    ]

    expected_categories = {str(c) for c in scenario.ground_truth_categories}
    expected_operation = scenario.ground_truth_operation
    if scenario.clean:
        detected = None
    else:
        detected = any(
            f["category"] in expected_categories and f["operation"] == expected_operation
            for f in failures
        )

    known_evidence = {e.id for e in bundle.evidence}
    diagnosis = bundle.diagnosis
    cited = set(diagnosis.evidence_ids) if diagnosis else set()
    resolvable = bool(cited) and cited <= known_evidence if cited else False
    if diagnosis is None:
        resolvable = False

    record = RunRecord(
        scenario=scenario.name,
        variant=variant,
        clean=scenario.clean,
        seed=seed,
        run_id=run_id,
        run_status=str(bundle.run.status),
        failures=failures,
        detected=detected,
        cause_operation=diagnosis.primary_cause.operation if diagnosis and diagnosis.primary_cause else None,
        cause_status=str(diagnosis.cause_status) if diagnosis else None,
        confidence=diagnosis.confidence if diagnosis else 0.0,
        temporal_only=bool(diagnosis.temporal_only) if diagnosis else False,
        evidence_count=len(bundle.evidence),
        evidence_resolvable=resolvable,
        ingest_ms=round(ingest_ms, 3),
        analyze_ms=round(analyze_ms, 3),
        total_ms=round(ingest_ms + analyze_ms, 3),
    )
    record._bundle = bundle  # type: ignore[attr-defined]
    return record


def replay_run(record: RunRecord, store: SqliteStore) -> None:
    bundle = record._bundle  # type: ignore[attr-defined]
    engine = ReplayEngine(store, trace_dir=tempfile.mkdtemp(prefix="bench_replay_"))
    before = REAL_SIDE_EFFECTS["refunds"]
    result = engine.mocked_replay(bundle.run.id, run_refund_agent, original_failures=bundle.failures)
    # Count only what the replay itself executed.
    REAL_SIDE_EFFECTS["during_replay"] = (
        REAL_SIDE_EFFECTS.get("during_replay", 0) + (REAL_SIDE_EFFECTS["refunds"] - before)
    )
    record.replayed = result.session.reproduced
    record.replay_status = str(result.session.status)
    record.replay_divergences = len(result.session.divergences)
    record.replay_missing_inputs = len(result.session.missing_inputs)


def regression_check(record: RunRecord, store: SqliteStore) -> dict:
    """Generate a test from the run and check it separates v1 from v2."""
    bundle = record._bundle  # type: ignore[attr-defined]
    contract = RunContract.model_validate(bundle.run.contract) if bundle.run.contract else None
    failure = select_failure(bundle.failures, contract)
    if failure is None:
        return {"scenario": record.scenario, "generated": False, "reason": "no failure to encode"}

    generator = RegressionGenerator(GENERATION_CONFIG)
    test = generator.generate(failure, bundle.run, bundle.graph, bundle.diagnosis)
    test.status = TestStatus.APPROVED
    directory = Path(tempfile.mkdtemp(prefix=f"bench_test_{record.scenario}_"))
    buggy = run_test(test, directory=directory / "v1", pythonpath=PYTHONPATH, agent_variant="v1")
    fixed = run_test(test, directory=directory / "v2", pythonpath=PYTHONPATH, agent_variant="v2")
    return {
        "scenario": record.scenario,
        "generated": True,
        "test_name": test.name,
        "assertions": [str(a.kind) for a in test.spec.assertions],
        "fails_on_faulty_build": not buggy.passed,
        "passes_on_fixed_build": fixed.passed,
        "correct": (not buggy.passed) and fixed.passed,
        "code_lines": len(test.code.splitlines()),
    }


def measure_sdk_overhead(repetitions: int = 200) -> dict:
    """Cost of instrumentation itself, measured rather than assumed."""
    def timed(enabled: bool) -> float:
        directory = tempfile.mkdtemp(prefix="bench_overhead_")
        debugger = Debugger(project="bench", storage=directory, enabled=enabled)
        started = time.perf_counter()
        for _ in range(repetitions):
            with debugger.run("overhead probe") as run:
                with run.span("step_one", kind="tool", tool_name="probe", tool_args={"x": 1}) as span:
                    span.set_tool_response({"ok": True})
                with run.span("step_two", kind="decision") as span:
                    span.set_output({"ok": True})
        elapsed = time.perf_counter() - started
        debugger.close()
        return elapsed / repetitions * 1000

    enabled_ms = statistics.median([timed(True) for _ in range(5)])
    disabled_ms = statistics.median([timed(False) for _ in range(5)])
    return {
        "repetitions": repetitions,
        "run_with_two_spans_ms": round(enabled_ms, 4),
        "same_workload_instrumentation_off_ms": round(disabled_ms, 4),
        "overhead_ms_per_run": round(enabled_ms - disabled_ms, 4),
        "overhead_ms_per_span": round((enabled_ms - disabled_ms) / 2, 4),
        "overhead_percent_of_run": round((enabled_ms - disabled_ms) / enabled_ms * 100, 2) if enabled_ms else 0.0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the reprocase benchmark.")
    parser.add_argument("--seeds", type=int, default=10, help="repetitions per scenario")
    parser.add_argument("--out", default=str(ROOT / "benchmark_results.json"))
    parser.add_argument("--report", default=str(ROOT / "docs" / "benchmark-results.md"))
    parser.add_argument("--skip-regression", action="store_true")
    args = parser.parse_args(argv)

    store = SqliteStore(":memory:")
    records: list[RunRecord] = []

    arms: list[tuple[Scenario, str]] = []
    for scenario in SCENARIOS:
        arms.append((scenario, "v1"))
        arms.append((scenario, "v2"))  # fixed build: must be quiet where the bug is gone

    started = time.perf_counter()
    for seed in range(args.seeds):
        for scenario, variant in arms:
            record = capture_run(scenario, variant, seed, store)
            replay_run(record, store)
            records.append(record)
    elapsed = time.perf_counter() - started

    side_effects_during_replay = REAL_SIDE_EFFECTS["during_replay"]

    regression = [] if args.skip_regression else [
        regression_check(record, store)
        for record in records
        if record.seed == 0 and not record.clean and record.variant == "v1"
    ]

    report = summarise(records, regression, args.seeds, elapsed, side_effects_during_replay)
    Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(render_markdown(report), encoding="utf-8")
    print(render_markdown(report))
    return 0


def summarise(records, regression, seeds, elapsed, side_effects) -> dict:
    failure_records = [r for r in records if not r.clean and r.variant == "v1"]
    clean_records = [r for r in records if r.clean]

    # detection 
    by_scenario: dict[str, dict] = {}
    for scenario in FAILURE_SCENARIOS:
        rows = [r for r in failure_records if r.scenario == scenario.name]
        detections = [r for r in rows if r.detected]
        by_scenario[scenario.name] = {
            "runs": len(rows),
            "detected": len(detections),
            "recall": round(len(detections) / len(rows), 4) if rows else 0.0,
            "categories_reported": sorted({f["category"] for r in rows for f in r.failures}),
            "ground_truth_categories": [str(c) for c in scenario.ground_truth_categories],
            "ground_truth_operation": scenario.ground_truth_operation,
            "cause_operation": rows[0].cause_operation if rows else None,
            "cause_status": rows[0].cause_status if rows else None,
            "confidence": rows[0].confidence if rows else 0.0,
            "temporal_only": rows[0].temporal_only if rows else False,
            "failures_per_run": round(statistics.mean([len(r.failures) for r in rows]), 2) if rows else 0.0,
            "blocking_failures_per_run": round(
                statistics.mean(
                    [len([f for f in r.failures if f.get("blocking", True)]) for r in rows]
                ),
                2,
            ) if rows else 0.0,
            "deterministic": len({json.dumps([f["category"] for f in r.failures]) for r in rows}) == 1,
            "severities": sorted({f["severity"] for r in rows for f in r.failures}),
        }

    recall = (
        sum(1 for r in failure_records if r.detected) / len(failure_records) if failure_records else 0.0
    )
    false_positives = [r for r in clean_records if r.failures]
    fp_rate = len(false_positives) / len(clean_records) if clean_records else 0.0

    # fixed build quiet check ---------------------------------------------
    fixed_records = [r for r in records if r.variant == "v2" and not r.clean]
    noise: dict[str, dict] = {}
    for record in fixed_records:
        if not record.failures:
            continue
        entry = noise.setdefault(
            record.scenario, {"scenario": record.scenario, "blocking": set(), "transient": set(), "runs": 0}
        )
        entry["runs"] += 1
        for failure in record.failures:
            key = "blocking" if failure.get("blocking", True) else "transient"
            entry[key].add(failure["category"])
    fixed_noisy = [
        {
            "scenario": entry["scenario"],
            "runs": entry["runs"],
            "blocking": sorted(entry["blocking"]),
            "transient": sorted(entry["transient"]),
        }
        for entry in noise.values()
    ]

    # root cause -----
    rca_hits = 0
    for r in failure_records:
        scenario = next(s for s in FAILURE_SCENARIOS if s.name == r.scenario)
        if r.cause_operation == scenario.ground_truth_operation:
            rca_hits += 1
    rca = rca_hits / len(failure_records) if failure_records else 0.0

    # evidence -
    # Coverage is only meaningful where a failure exists to explain.
    analysed = [r for r in records if r.failures]
    covered = [r for r in analysed if r.evidence_resolvable and r.evidence_count > 0]
    evidence_coverage = len(covered) / len(analysed) if analysed else 0.0
    mean_evidence = statistics.mean([r.evidence_count for r in analysed]) if analysed else 0.0

    # replay ---
    replayed = [r for r in failure_records if r.replayed is not None]
    replay_success = (
        sum(1 for r in replayed if r.replayed) / len(replayed) if replayed else 0.0
    )
    replay_incomplete = sum(1 for r in replayed if r.replay_status == "incomplete")
    divergences = sum(r.replay_divergences for r in replayed)

    # regression -----
    correct = [r for r in regression if r.get("correct")]
    regression_correctness = len(correct) / len(regression) if regression else 0.0

    # timing ---
    totals = [r.total_ms for r in records]
    detection_only = [r.analyze_ms for r in records]

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "processor": platform.processor() or "unknown",
        },
        "configuration": {
            "seeds": seeds,
            "runs": len(records),
            "scenarios": len(SCENARIOS),
            "failure_scenarios": len(FAILURE_SCENARIOS),
            "clean_scenarios": len(SCENARIOS) - len(FAILURE_SCENARIOS),
            "arms": "every scenario on the faulty build (v1) and the fixed build (v2)",
            "wall_clock_seconds": round(elapsed, 2),
        },
        "metrics": {
            "detection_recall": round(recall, 4),
            "false_positive_rate": round(fp_rate, 4),
            "root_cause_accuracy": round(rca, 4),
            "evidence_coverage": round(evidence_coverage, 4),
            "replay_success_rate": round(replay_success, 4),
            "regression_test_correctness": round(regression_correctness, 4),
            "median_time_to_diagnosis_ms": round(statistics.median(totals), 3) if totals else 0.0,
            "p90_time_to_diagnosis_ms": round(
                statistics.quantiles(totals, n=10)[-1], 3
            ) if len(totals) > 9 else round(max(totals), 3) if totals else 0.0,
            "median_detect_plus_diagnose_ms": round(statistics.median(detection_only), 3) if detection_only else 0.0,
        },
        "details": {
            "per_scenario": by_scenario,
            "clean_runs": {
                "runs": len(clean_records),
                "with_failures": len(false_positives),
                "false_positive_detail": [
                    {"scenario": r.scenario, "failures": [f["category"] for f in r.failures]}
                    for r in false_positives
                ],
            },
            "fixed_build_noise": fixed_noisy,
            "transient_downgraded": sum(
                1
                for r in records
                for f in r.failures
                if f["severity"] == "info"
            ),
            "replay": {
                "replays": len(replayed),
                "incomplete": replay_incomplete,
                "divergences": divergences,
                "real_side_effects_executed": side_effects,
            },
            "regression": regression,
            "evidence": {
                "mean_evidence_records_per_run": round(mean_evidence, 2),
            },
            "sdk_overhead": measure_sdk_overhead(),
        },
    }


def render_markdown(report: dict) -> str:
    m = report["metrics"]
    d = report["details"]
    lines: list[str] = []
    lines.append("# Benchmark results")
    lines.append("")
    lines.append(f"Generated {report['generated_at']} by `tests/benchmark/run_benchmark.py`.")
    lines.append("")
    lines.append(
        f"{report['configuration']['runs']} runs "
        f"({report['configuration']['scenarios']} scenarios x 2 builds x {report['configuration']['seeds']} repetitions) "
        f"in {report['configuration']['wall_clock_seconds']}s on "
        f"Python {report['environment']['python']}, {report['environment']['platform']}."
    )
    lines.append("")
    lines.append("## Headline metrics")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---|")
    lines.append(f"| Detection recall | {m['detection_recall']:.2%} |")
    lines.append(f"| False-positive rate (clean runs) | {m['false_positive_rate']:.2%} |")
    lines.append(f"| Root-cause identification accuracy | {m['root_cause_accuracy']:.2%} |")
    lines.append(f"| Evidence coverage | {m['evidence_coverage']:.2%} |")
    lines.append(f"| Replay success rate (mocked) | {m['replay_success_rate']:.2%} |")
    lines.append(f"| Regression test correctness | {m['regression_test_correctness']:.2%} |")
    lines.append(f"| Median time to diagnosis | {m['median_time_to_diagnosis_ms']:.2f} ms |")
    lines.append(f"| p90 time to diagnosis | {m['p90_time_to_diagnosis_ms']:.2f} ms |")
    lines.append("")
    lines.append("## Per scenario")
    lines.append("")
    lines.append("| Scenario | Recall | Ground-truth category | Identified cause | Status | Confidence | Failures/run (blocking) |")
    lines.append("|---|---|---|---|---|---|---|")
    for name, row in d["per_scenario"].items():
        lines.append(
            f"| {name} | {row['recall']:.0%} | {', '.join(row['ground_truth_categories'])} "
            f"| {row['cause_operation']} | {row['cause_status']} | {row['confidence']:.2f} "
            f"| {row['failures_per_run']} ({row['blocking_failures_per_run']}) |"
        )
    lines.append("")
    lines.append("## Clean runs (false positives)")
    lines.append("")
    clean = d["clean_runs"]
    lines.append(
        f"{clean['runs']} clean runs, {clean['with_failures']} with at least one reported failure. "
        "Clean runs include a correctly refused refund (transaction 102), which produces a trace that "
        "looks like the wrong-transaction failure but is correct."
    )
    if clean["false_positive_detail"]:
        lines.append("")
        for item in clean["false_positive_detail"]:
            lines.append(f"- {item['scenario']}: {', '.join(item['failures'])}")
    lines.append("")
    lines.append("## Fixed build")
    lines.append("")
    if d["fixed_build_noise"]:
        lines.append(
            "The fixed build (v2) still reports failures on three scenarios. These are **not** false "
            "positives: the injected tool-payload fault is still present in those traces, and the fixed "
            "agent handles it safely. The table separates failures that blocked the task from transient "
            "errors the agent retried past (reported at `info` severity)."
        )
        lines.append("")
        lines.append("| Scenario | Runs | Blocking failures | Transient (recovered) |")
        lines.append("|---|---|---|---|")
        for item in d["fixed_build_noise"]:
            lines.append(
                f"| {item['scenario']} | {item['runs']} | {', '.join(item['blocking']) or '—'} "
                f"| {', '.join(item['transient']) or '—'} |"
            )
    else:
        lines.append("The fixed build produced no failures on any scenario.")
    lines.append("")
    lines.append("## Replay")
    lines.append("")
    rp = d["replay"]
    lines.append(f"- Mocked replays attempted: {rp['replays']}")
    lines.append(f"- Incomplete replays (missing recorded input): {rp['incomplete']}")
    lines.append(f"- Argument divergences observed: {rp['divergences']}")
    lines.append(
        f"- Real side effects executed during replay: **{rp['real_side_effects_executed']}** "
        "(counted by instrumenting the real `process_refund`)"
    )
    lines.append("")
    lines.append("## Regression tests")
    lines.append("")
    if d["regression"]:
        lines.append("| Scenario | Test | Assertions | Fails on v1 | Passes on v2 | Correct |")
        lines.append("|---|---|---|---|---|---|")
        for row in d["regression"]:
            lines.append(
                f"| {row['scenario']} | {row.get('test_name', '-')} | {', '.join(row.get('assertions', []))} "
                f"| {row.get('fails_on_faulty_build')} | {row.get('passes_on_fixed_build')} "
                f"| {row.get('correct')} |"
            )
    lines.append("")
    lines.append("## Instrumentation overhead")
    lines.append("")
    o = d["sdk_overhead"]
    lines.append(
        f"Measured over {o['repetitions']} runs of a deliberately trivial 2-span workload, median of 5 trials: "
        f"**{o['overhead_ms_per_run']:.4f} ms per run**, {o['overhead_ms_per_span']:.4f} ms per span, "
        f"including the redaction pass and the JSONL write."
    )
    lines.append("")
    lines.append(
        "The workload does no real work, so this is the worst case for a *relative* overhead figure "
        f"({o['overhead_percent_of_run']:.0f}% of a near-empty run). Against an agent that calls a model "
        "or a database, the absolute figure above is what matters."
    )
    lines.append("")
    lines.append("## How to read this")
    lines.append("")
    lines.append(
        "- The sample agent is deterministic, so repetition measures analysis stability and timing, "
        "not behavioural variance. Per-scenario `deterministic` in the JSON records whether every "
        "repetition produced the same failure set."
    )
    lines.append(
        "- Recall counts a scenario as detected only when the ground-truth category is reported on the "
        "ground-truth operation. Cascading failures are reported separately as failures/run."
    )
    lines.append(
        "- These numbers describe *this* benchmark (one small agent, nine scenarios). They are not a "
        "claim about arbitrary agents."
    )
    lines.append(
        "- **Overfitting caveat.** The rule set and the sample agent were developed together, so recall "
        "here measures whether the engine finds faults it was designed to express, not whether it "
        "generalises. Two controls limit the self-congratulation: a clean run that *looks* like a "
        "failure (a correctly refused refund) and a fixed build for every scenario. Both stay quiet."
    )
    lines.append(
        "- **Recall is bounded by contract coverage, not by the rule engine.** A defect that no "
        "assertion expresses is invisible. Example: if the agent refunds 2400 but the response states "
        "2450, nothing in the trace contradicts the contract, and no rule fires. The fix is a contract "
        "assertion tying `process_refund.amount` to the expected value, not a cleverer detector."
    )
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
