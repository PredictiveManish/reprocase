"""Detection rules: each category fires on its own evidence, and stays quiet otherwise."""

from __future__ import annotations

import pytest

from reprocase_core.detection import DetectionConfig, Detector
from reprocase_core.models import (
    AssertionKind,
    Certainty,
    ContractAssertion,
    FailureCategory,
    Run,
    RunContract,
    RunStatus,
    Severity,
    Span,
    SpanKind,
    SpanStatus,
    ToolContract,
)
from reprocase_core.reconstruction import build_graph

T0 = "2026-01-01T00:00:00+00:00"


def make_run(spans, contract=None, status=RunStatus.OK, error=None, output=None, input=None):
    run = Run(
        id="run_x",
        project_id="p",
        task="Process refund for transaction 103",
        status=status,
        started_at=T0,
        contract=contract.model_dump(mode="json") if contract else None,
        error=error,
        output=output,
        input=input,
    )
    graph = build_graph(run, spans)
    return run, graph


def tool(span_id, name, *, args=None, response=None, status=SpanStatus.OK, error=None,
         duration=10.0, side_effect=False, retries=0, attempt=1, depends_on=None, seq=1):
    return Span(
        id=span_id,
        run_id="run_x",
        name=name,
        kind=SpanKind.TOOL,
        status=status,
        started_at=T0,
        duration_ms=duration,
        seq=seq,
        tool_name=name,
        tool_args=args or {},
        tool_response=response,
        error=error,
        side_effect=side_effect,
        retries=retries,
        attempt=attempt,
        depends_on=depends_on or [],
    )


def categories(result):
    return [str(f.category) for f in result.failures]


# -- 1. tool execution error ----------------------------------------------
def test_tool_execution_error():
    run, graph = make_run(
        [tool("a", "lookup", status=SpanStatus.ERROR, error={"type": "ValueError", "message": "bad id"})]
    )
    result = Detector().detect(run, graph)
    assert "tool_execution_error" in categories(result)
    failure = next(f for f in result.failures if str(f.category) == "tool_execution_error")
    assert failure.severity == Severity.HIGH
    assert failure.certainty == Certainty.OBSERVED
    assert failure.evidence_ids, "a failure without evidence is not allowed"


def test_tool_ok_field_failure():
    contract = RunContract(tools=[ToolContract(name="process_refund", ok_field="ok", side_effects=True)])
    run, graph = make_run([tool("a", "process_refund", response={"ok": False, "error": "declined"})], contract)
    assert "tool_execution_error" in categories(Detector().detect(run, graph))


def test_timeout_is_not_double_counted_as_tool_error():
    run, graph = make_run(
        [tool("a", "lookup", status=SpanStatus.ERROR, error={"type": "ToolTimeout", "message": "timed out"})]
    )
    cats = categories(Detector().detect(run, graph))
    assert "tool_timeout" in cats
    assert "tool_execution_error" not in cats


# -- 2. invalid tool arguments --------------------------------------------
def test_invalid_tool_arguments_missing_and_wrong_type():
    contract = RunContract(tools=[ToolContract(name="lookup", required_args={"transaction_id": "str", "amount": "number"})])
    run, graph = make_run([tool("a", "lookup", args={"transaction_id": 103})], contract)
    result = Detector().detect(run, graph)
    failure = next(f for f in result.failures if str(f.category) == "invalid_tool_arguments")
    assert "amount" in failure.attributes["missing"]
    assert "transaction_id" in failure.attributes["wrong_type"]


def test_valid_arguments_do_not_fire():
    contract = RunContract(tools=[ToolContract(name="lookup", required_args={"transaction_id": "str"})])
    run, graph = make_run([tool("a", "lookup", args={"transaction_id": "103"})], contract)
    assert "invalid_tool_arguments" not in categories(Detector().detect(run, graph))


# -- 3. timeout 
def test_declared_timeout_exceeded():
    contract = RunContract(tools=[ToolContract(name="lookup", timeout_ms=100)])
    run, graph = make_run([tool("a", "lookup", duration=250.0)], contract)
    failure = next(f for f in Detector().detect(run, graph).failures if str(f.category) == "tool_timeout")
    assert failure.certainty == Certainty.INFERRED
    assert failure.attributes["declared_timeout_ms"] == 100


# -- 4. missing expected tool call ---------------------------------------
def test_missing_expected_tool_call():
    contract = RunContract(expected_tools=["lookup", "check_eligibility"])
    run, graph = make_run([tool("a", "lookup")], contract)
    failures = [f for f in Detector().detect(run, graph).failures if str(f.category) == "missing_expected_tool_call"]
    assert len(failures) == 1
    assert failures[0].attributes["expected_tool"] == "check_eligibility"


# -- 5. invalid output schema --------------------------------------------
def test_invalid_output_schema():
    contract = RunContract(
        tools=[ToolContract(name="lookup", output_schema={"transaction_id": "str", "amount": "number"})]
    )
    run, graph = make_run([tool("a", "lookup", response={"txn": "103", "amt": "2500"})], contract)
    failure = next(f for f in Detector().detect(run, graph).failures if str(f.category) == "invalid_output_schema")
    assert len(failure.attributes["problems"]) >= 2


def test_schema_rule_is_skipped_when_the_call_raised():
    """There is no response to validate; the error rule owns this failure."""
    contract = RunContract(tools=[ToolContract(name="lookup", output_schema={"amount": "number"})])
    run, graph = make_run(
        [tool("a", "lookup", status=SpanStatus.ERROR, error={"type": "ToolTimeout", "message": "timed out"})],
        contract,
    )
    assert "invalid_output_schema" not in categories(Detector().detect(run, graph))


# -- 6. failed assertion --------------------------------------------------
def test_recorded_evaluation_failure():
    from reprocase_core.models import Evaluation

    run, graph = make_run([tool("a", "lookup")])
    graph.evaluations = [
        Evaluation(id="e1", run_id="run_x", span_id="a", name="amount_matches", passed=False, details={"x": 1})
    ]
    failure = next(f for f in Detector().detect(run, graph).failures if str(f.category) == "failed_assertion")
    assert failure.certainty == Certainty.OBSERVED
    assert "amount_matches" in failure.title


def test_contract_assertion_tool_argument_mismatch():
    contract = RunContract(
        assertions=[
            ContractAssertion(
                name="uses_requested_transaction",
                kind=AssertionKind.TOOL_ARG_EQUALS,
                tool="lookup",
                arg="transaction_id",
                expected="103",
                severity="high",
            )
        ]
    )
    run, graph = make_run([tool("a", "lookup", args={"transaction_id": "102"})], contract)
    failure = next(f for f in Detector().detect(run, graph).failures if str(f.category) == "failed_assertion")
    assert "102" in failure.title and "103" in failure.title
    assert failure.span_id == "a", "the assertion must point at the operation that broke it"


def test_contract_assertion_accepts_equivalent_scalar_types():
    contract = RunContract(
        assertions=[
            ContractAssertion(
                name="id", kind=AssertionKind.TOOL_ARG_EQUALS, tool="lookup", arg="transaction_id", expected="103"
            )
        ]
    )
    run, graph = make_run([tool("a", "lookup", args={"transaction_id": 103})], contract)
    assert "failed_assertion" not in categories(Detector().detect(run, graph))


# -- 7. unexpected state transition --------------------------------------
def test_prerequisite_violation():
    contract = RunContract(requires_before={"process_refund": ["check_eligibility"]})
    run, graph = make_run([tool("a", "process_refund", seq=1, side_effect=True)], contract)
    failure = next(
        f for f in Detector().detect(run, graph).failures if str(f.category) == "unexpected_state_transition"
    )
    assert failure.attributes["prerequisite"] == "check_eligibility"


def test_allowed_transitions_violation():
    contract = RunContract(allowed_transitions={"check_eligibility": ["process_refund"]})
    run, graph = make_run([tool("a", "check_eligibility", seq=1), tool("b", "lookup", seq=2)], contract)
    assert "unexpected_state_transition" in categories(Detector().detect(run, graph))


# -- 8. missing task completion ------------------------------------------
def test_missing_final_span():
    contract = RunContract(required_final_span="final_response")
    run, graph = make_run([tool("a", "lookup")], contract)
    failure = next(f for f in Detector().detect(run, graph).failures if str(f.category) == "missing_task_completion")
    assert failure.attributes["required_final_span"] == "final_response"


def test_empty_run_is_weak_not_confident():
    run, graph = make_run([])
    failures = [f for f in Detector().detect(run, graph).failures if str(f.category) == "missing_task_completion"]
    assert failures and failures[0].certainty == Certainty.WEAK


# -- 9. repeated retries -------------------------------------------------
def test_duplicate_side_effect_execution():
    run, graph = make_run(
        [
            tool("a", "process_refund", side_effect=True, seq=1),
            tool("b", "process_refund", side_effect=True, seq=2),
        ]
    )
    failure = next(f for f in Detector().detect(run, graph).failures if str(f.category) == "repeated_retries")
    assert failure.severity == Severity.CRITICAL
    assert failure.attributes["count"] == 2


def test_retry_counter_over_threshold():
    run, graph = make_run([tool("a", "lookup", retries=4)])
    assert "repeated_retries" in categories(Detector().detect(run, graph))


def test_single_call_to_a_side_effecting_tool_is_fine():
    run, graph = make_run([tool("a", "process_refund", side_effect=True)])
    assert "repeated_retries" not in categories(Detector().detect(run, graph))


# -- 10. execution termination -------------------------------------------
def test_run_error_termination():
    run, graph = make_run([tool("a", "lookup")], status=RunStatus.ERROR, error={"type": "ToolTimeout", "message": "x"})
    failure = next(f for f in Detector().detect(run, graph).failures if str(f.category) == "execution_termination")
    assert failure.severity == Severity.CRITICAL


def test_incomplete_span_termination():
    run, graph = make_run([tool("a", "lookup", status=SpanStatus.INCOMPLETE)])
    assert "execution_termination" in categories(Detector().detect(run, graph))


# -- negative / hygiene ---------------------------------------------------
def test_clean_run_produces_no_failures(analyzed):
    bundle = analyzed("none")
    assert bundle.failures == [], [f.title for f in bundle.failures]


def test_no_contract_means_no_contract_rules():
    run, graph = make_run([tool("a", "lookup")], contract=None)
    cats = categories(Detector().detect(run, graph))
    assert "missing_expected_tool_call" not in cats
    assert "missing_task_completion" not in cats


def test_invalid_contract_is_reported_not_guessed():
    run, graph = make_run([tool("a", "lookup")])
    run.contract = {"expected_tools": "not-a-list"}
    result = Detector().detect(run, graph)
    assert result.contract is None
    assert result.contract_error
    assert any("contract" in note for note in result.notes)


def test_failures_are_ordered_by_severity():
    run, graph = make_run(
        [tool("a", "lookup", status=SpanStatus.ERROR, error={"type": "X", "message": "y"})],
        status=RunStatus.ERROR,
        error={"type": "X", "message": "y"},
    )
    result = Detector().detect(run, graph)
    ranks = [Severity(f.severity).rank for f in result.failures]
    assert ranks == sorted(ranks, reverse=True)


def test_rule_failure_does_not_lose_other_results(monkeypatch):
    from reprocase_core.detection import engine as engine_module

    def boom(ctx):
        raise RuntimeError("rule is broken")

    monkeypatch.setitem(engine_module.ALL_RULES, "broken", boom)
    run, graph = make_run([tool("a", "lookup", status=SpanStatus.ERROR, error={"type": "X", "message": "y"})])
    result = Detector(DetectionConfig(enabled_rules=["broken", "tool_execution_error"])).detect(run, graph)
    assert "tool_execution_error" in categories(result)
    assert any("broken" in note for note in result.notes)
