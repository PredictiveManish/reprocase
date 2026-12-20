"""The whole product workflow, in the order a developer would use it.

capture -> reconstruct -> detect -> diagnose -> replay -> regression test -> verify fix
"""

from __future__ import annotations

import pathlib

from reprocase_core.models import CauseStatus, TestStatus
from reprocase_core.regression import (
    GenerationConfig,
    RegressionGenerator,
    run_test,
)
from reprocase_core.replay import ReplayEngine
from tests.conftest import PYTHONPATH_ENTRIES

CONFIG = GenerationConfig(
    agent_module="refund_agent.agent",
    agent_entry="run_refund_agent",
    tools_factory="refund_agent.tools:build_tools",
)


def test_end_to_end_workflow(pipeline, store, capture, tmp_path):
    # 1. capture
    directory = capture("wrong_transaction")

    # 2. reconstruct + 3. detect + 4. diagnose
    bundle = pipeline.ingest_and_analyze_directory(directory)[0]
    assert bundle.run.status.value == "ok", "the agent did not crash: this is a silent failure"
    assert [s.name for s in bundle.graph.walk()][0] == "refund_agent"
    assert bundle.failures, "a silent failure must still be detected"
    assert bundle.diagnosis.cause_status == CauseStatus.SUSPECTED
    assert bundle.diagnosis.primary_cause.operation == "lookup_transaction"

    # 5. reproduce
    replay = ReplayEngine(store, trace_dir=str(tmp_path / "replays")).mocked_replay(
        bundle.run.id, _agent(), original_failures=bundle.failures
    )
    assert replay.session.reproduced is True
    assert replay.session.is_reproduction is True
    diagnosis = ReplayEngine(store).record_verification(bundle.diagnosis, replay)
    assert diagnosis.cause_status == CauseStatus.SUSPECTED, "reproduction is not confirmation"

    # 6. regression test
    generator = RegressionGenerator(CONFIG)
    test = generator.generate(bundle.failures[0], bundle.run, bundle.graph, diagnosis)
    assert test.status == TestStatus.DRAFT

    # 7. verify the fix: the test must fail on the faulty build, pass on the fix
    test.status = TestStatus.APPROVED
    buggy = run_test(test, directory=tmp_path / "v1", pythonpath=PYTHONPATH_ENTRIES, agent_variant="v1")
    fixed = run_test(test, directory=tmp_path / "v2", pythonpath=PYTHONPATH_ENTRIES, agent_variant="v2")
    assert not buggy.passed
    assert fixed.passed

    from reprocase_core.diagnosis import confirm

    confirmed = confirm(
        diagnosis,
        method="regression_test",
        passed=True,
        counterfactual=True,
        detail="fails on v1, passes on v2",
        regression_test_id=test.id,
    )
    assert confirmed.cause_status == CauseStatus.CONFIRMED


def test_every_failure_scenario_is_detected_at_the_right_operation(pipeline, capture):
    from refund_agent.scenarios import FAILURE_SCENARIOS

    for scenario in FAILURE_SCENARIOS:
        bundle = pipeline.ingest_and_analyze_directory(capture(scenario.name))[0]
        categories = {str(f.category) for f in bundle.failures}
        assert set(c.value for c in scenario.ground_truth_categories) & categories, (
            f"{scenario.name}: expected one of {scenario.ground_truth_categories}, got {categories}"
        )
        assert bundle.diagnosis.primary_cause is not None, scenario.name
        assert bundle.diagnosis.primary_cause.operation == scenario.ground_truth_operation, (
            f"{scenario.name}: cause was {bundle.diagnosis.primary_cause.operation}"
        )


def test_clean_scenario_produces_no_failures(pipeline, capture):
    bundle = pipeline.ingest_and_analyze_directory(capture("none"))[0]
    assert bundle.failures == []
    assert bundle.diagnosis.cause_status == CauseStatus.INCONCLUSIVE


def test_analysis_is_idempotent(pipeline, capture):
    directory = capture("wrong_transaction")
    first = pipeline.ingest_and_analyze_directory(directory)[0]
    second = pipeline.analyze_run(first.run.id)
    assert [f.title for f in first.failures] == [f.title for f in second.failures]
    assert len(pipeline.store.list_failures(first.run.id)) == len(first.failures), "no duplicate rows"


def _agent():
    from refund_agent.agent import run_refund_agent

    return run_refund_agent
