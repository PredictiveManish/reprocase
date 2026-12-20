"""Regression generation: determinism, the approval gate, and fix verification."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from reprocase_core.models import AssertionKind, RunContract, TestStatus
from reprocase_core.regression import (
    GenerationConfig,
    RegressionGenerator,
    TestNotApproved,
    materialize,
    render_test,
    run_test,
    select_failure,
)

from tests.conftest import PYTHONPATH_ENTRIES, TASK

T0 = datetime(2026, 1, 1, tzinfo=UTC)


CONFIG = GenerationConfig(
    agent_module="refund_agent.agent",
    agent_entry="run_refund_agent",
    tools_factory="refund_agent.tools:build_tools",
)


@pytest.fixture()
def generator() -> RegressionGenerator:
    return RegressionGenerator(CONFIG)


def _generate(analyzed, generator, scenario="wrong_transaction"):
    bundle = analyzed(scenario)
    contract = RunContract.model_validate(bundle.run.contract) if bundle.run.contract else None
    failure = select_failure(bundle.failures, contract)
    assert failure is not None
    return generator.generate(failure, bundle.run, bundle.graph, bundle.diagnosis), bundle


# -- generation 
def test_generated_test_cites_its_origin(analyzed, generator):
    test, bundle = _generate(analyzed, generator)
    assert bundle.run.id in test.code
    assert test.failure_id in test.code
    assert test.origin["run_id"] == bundle.run.id
    assert test.origin["detection_method"].startswith("rule:")
    assert test.status == TestStatus.DRAFT


def test_generation_is_deterministic(analyzed, generator):
    bundle = analyzed("wrong_transaction")
    failure = next(f for f in bundle.failures if str(f.category) == "failed_assertion")
    first = generator.generate(failure, bundle.run, bundle.graph, bundle.diagnosis)
    second = generator.generate(failure, bundle.run, bundle.graph, bundle.diagnosis)
    assert first.code == second.code
    assert first.spec.model_dump() == second.spec.model_dump()


def test_assertion_is_copied_from_the_contract(analyzed, generator):
    test, _ = _generate(analyzed, generator)
    assertion = next(a for a in test.spec.assertions if a.kind == AssertionKind.TOOL_ARG_EQUALS)
    assert assertion.tool == "lookup_transaction"
    assert assertion.arg == "transaction_id"
    assert assertion.expected == "103"


def test_mocks_are_embedded_so_the_test_is_self_contained(analyzed, generator):
    test, _ = _generate(analyzed, generator)
    assert "RECORDED_CALLS" in test.code
    assert "lookup_transaction" in test.code
    assert "import" in test.code and "run_scenario" in test.code


def test_generated_code_compiles(analyzed, generator):
    for scenario in ("wrong_transaction", "missing_tool", "duplicate_tool", "tool_timeout"):
        test, _ = _generate(analyzed, generator, scenario)
        compile(test.code, f"{test.name}.py", "exec")


def test_unreconstructable_assertion_is_flagged_not_invented():
    """A recorded evaluation has no predicate we can recover; say so."""
    from reprocase_core.models import (
        Certainty,
        Evaluation,
        Failure,
        FailureCategory,
        Run,
        Severity,
        Span,
    )
    from reprocase_core.reconstruction import build_graph

    run = Run(id="r", project_id="p", task=TASK, started_at=T0)
    span = Span(id="s", run_id="r", name="check", started_at=T0, seq=1)
    graph = build_graph(run, [span])
    failure = Failure(
        id="f",
        run_id="r",
        span_id="s",
        category=FailureCategory.FAILED_ASSERTION,
        severity=Severity.MEDIUM,
        certainty=Certainty.OBSERVED,
        detection_method="rule:failed_assertion.recorded/v1",
        title="assertion failed",
        attributes={"assertion": "custom_check"},
    )
    test = RegressionGenerator(CONFIG).generate(failure, run, graph, None)
    assert test.spec.notes and "cannot be reconstructed" in test.spec.notes[0]


# -- approval gate ---
def test_draft_cannot_run(analyzed, generator, tmp_path):
    test, _ = _generate(analyzed, generator)
    with pytest.raises(TestNotApproved):
        run_test(test, directory=tmp_path, pythonpath=PYTHONPATH_ENTRIES)


def test_rejected_test_is_not_written(analyzed, generator, tmp_path):
    test, _ = _generate(analyzed, generator)
    test.status = TestStatus.REJECTED
    with pytest.raises(TestNotApproved):
        materialize(test, tmp_path)


def test_approved_test_is_written_to_disk(analyzed, generator, tmp_path):
    test, _ = _generate(analyzed, generator)
    test.status = TestStatus.APPROVED
    path = materialize(test, tmp_path)
    assert path.exists() and path.read_text() == test.code


# -- fix verification 
@pytest.mark.parametrize(
    "scenario",
    ["wrong_transaction", "tool_timeout", "missing_tool", "duplicate_tool", "malformed_response"],
)
def test_test_fails_on_the_buggy_build_and_passes_on_the_fixed_one(analyzed, generator, tmp_path, scenario):
    test, _ = _generate(analyzed, generator, scenario)
    test.status = TestStatus.APPROVED
    buggy = run_test(test, directory=tmp_path / "buggy", pythonpath=PYTHONPATH_ENTRIES, agent_variant="v1")
    fixed = run_test(test, directory=tmp_path / "fixed", pythonpath=PYTHONPATH_ENTRIES, agent_variant="v2")
    assert not buggy.passed, f"{scenario}: the test must catch the bug\n{buggy.stdout_tail}"
    assert fixed.passed, f"{scenario}: the test must pass on the fix\n{fixed.stdout_tail}"


def test_render_without_a_tools_factory_falls_back_to_mocks():
    from reprocase_core.models import TestAssertion, TestSpec

    spec = TestSpec(
        name="test_x",
        description="d",
        agent_module="m",
        agent_entry="f",
        task="t",
        mocks=[{"tool": "a", "args": {}, "response": 1}],
        assertions=[TestAssertion(kind=AssertionKind.RUN_STATUS, expected="ok")],
    )
    code = render_test(spec, mode="mocks")
    assert "run_with_mocks" in code
    assert "expect.status_ok(result)" in code
