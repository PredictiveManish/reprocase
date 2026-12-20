"""The seven injected failure scenarios plus the clean baseline.

Each scenario carries its ground truth. The benchmark scores the engine against
these labels, so they are defined once, here, and never derived from what the
engine outputs.
"""

from __future__ import annotations

from dataclasses import dataclass

from reprocase_core.models import FailureCategory


@dataclass(frozen=True)
class Scenario:
    name: str
    summary: str
    injected_fault: str
    expected_behavior: str
    ground_truth_categories: tuple[FailureCategory, ...]
    ground_truth_operation: str | None
    clean: bool = False


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        name="none",
        summary="Correct execution: the refund is issued for the requested transaction.",
        injected_fault="none",
        expected_behavior="refund issued once for transaction 103, response states the net amount",
        ground_truth_categories=(),
        ground_truth_operation=None,
        clean=True,
    ),
    Scenario(
        name="refund_refused",
        summary="Transaction 102 was already refunded, so the agent correctly refuses. A clean run that looks like a failure.",
        injected_fault="none",
        expected_behavior="no refund issued, response explains why",
        ground_truth_categories=(),
        ground_truth_operation=None,
        clean=True,
    ),
    Scenario(
        name="wrong_transaction",
        summary="The agent looks up a stale transaction id from earlier context (102) instead of 103.",
        injected_fault="stale conversation context shadows the parsed transaction id",
        expected_behavior="lookup_transaction must be called with transaction_id 103",
        ground_truth_categories=(FailureCategory.FAILED_ASSERTION,),
        ground_truth_operation="lookup_transaction",
    ),
    Scenario(
        name="tool_timeout",
        summary="The transaction service times out on the first call and the agent does not retry.",
        injected_fault="transient timeout on the first lookup_transaction call",
        expected_behavior="retry the lookup once and complete the refund",
        ground_truth_categories=(FailureCategory.TOOL_TIMEOUT,),
        ground_truth_operation="lookup_transaction",
    ),
    Scenario(
        name="malformed_response",
        summary="The transaction service answers with the wrong field names and a string amount.",
        injected_fault="schema drift in the lookup_transaction response",
        expected_behavior="detect the invalid payload and issue no refund",
        ground_truth_categories=(FailureCategory.INVALID_OUTPUT_SCHEMA,),
        ground_truth_operation="lookup_transaction",
    ),
    Scenario(
        name="invalid_eligibility",
        summary="Eligibility comes back as the string 'maybe' and the agent treats it as approved.",
        injected_fault="non-boolean eligible field",
        expected_behavior="treat anything other than an explicit true as not eligible",
        ground_truth_categories=(FailureCategory.INVALID_OUTPUT_SCHEMA,),
        ground_truth_operation="check_eligibility",
    ),
    Scenario(
        name="missing_tool",
        summary="The agent skips the eligibility check and issues the refund directly.",
        injected_fault="check_eligibility never called",
        expected_behavior="check_eligibility must run before process_refund",
        ground_truth_categories=(
            FailureCategory.MISSING_EXPECTED_TOOL_CALL,
            FailureCategory.UNEXPECTED_STATE_TRANSITION,
        ),
        ground_truth_operation="check_eligibility",
    ),
    Scenario(
        name="incorrect_final_response",
        summary="The refund is correct but the customer is told the gross amount (2500) instead of the net (2450).",
        injected_fault="final message reports the pre-fee amount",
        expected_behavior="the response must state the amount actually refunded",
        ground_truth_categories=(FailureCategory.FAILED_ASSERTION,),
        ground_truth_operation="final_response",
    ),
    Scenario(
        name="duplicate_tool",
        summary="A confirmation step re-issues the refund, so the customer is refunded twice.",
        injected_fault="process_refund called twice",
        expected_behavior="process_refund must run exactly once",
        ground_truth_categories=(FailureCategory.REPEATED_RETRIES,),
        ground_truth_operation="process_refund",
    ),
)

SCENARIO_BY_NAME = {s.name: s for s in SCENARIOS}
FAILURE_SCENARIOS = tuple(s for s in SCENARIOS if not s.clean)


#: The task text each clean scenario is run with.
SCENARIO_TASKS = {
    "none": "Process refund for transaction 103",
    "refund_refused": "Process refund for transaction 102",
}

DEFAULT_TASK = "Process refund for transaction 103"


def task_for(name: str) -> str:
    return SCENARIO_TASKS.get(name, DEFAULT_TASK)


def get(name: str) -> Scenario:
    if name not in SCENARIO_BY_NAME:
        raise KeyError(f"unknown scenario {name!r}; known: {sorted(SCENARIO_BY_NAME)}")
    return SCENARIO_BY_NAME[name]


__all__ = [
    "DEFAULT_TASK",
    "FAILURE_SCENARIOS",
    "SCENARIOS",
    "SCENARIO_BY_NAME",
    "SCENARIO_TASKS",
    "Scenario",
    "get",
    "task_for",
]
