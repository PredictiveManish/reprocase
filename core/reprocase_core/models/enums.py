"""Enumerations shared by every layer. Persisted as their string values."""

from __future__ import annotations

from enum import StrEnum


class SpanKind(StrEnum):
    AGENT = "agent"
    TOOL = "tool"
    MODEL = "model"
    DECISION = "decision"
    CUSTOM = "custom"


class SpanStatus(StrEnum):
    OK = "ok"
    ERROR = "error"
    CANCELLED = "cancelled"
    INCOMPLETE = "incomplete"


class RunStatus(StrEnum):
    OK = "ok"
    ERROR = "error"
    INCOMPLETE = "incomplete"
    CANCELLED = "cancelled"


class RunMode(StrEnum):
    RECORD = "record"
    REPLAY = "replay"


class FailureCategory(StrEnum):
    """The ten categories the deterministic detector can raise."""

    TOOL_EXECUTION_ERROR = "tool_execution_error"
    INVALID_TOOL_ARGUMENTS = "invalid_tool_arguments"
    TOOL_TIMEOUT = "tool_timeout"
    MISSING_EXPECTED_TOOL_CALL = "missing_expected_tool_call"
    INVALID_OUTPUT_SCHEMA = "invalid_output_schema"
    FAILED_ASSERTION = "failed_assertion"
    UNEXPECTED_STATE_TRANSITION = "unexpected_state_transition"
    MISSING_TASK_COMPLETION = "missing_task_completion"
    REPEATED_RETRIES = "repeated_retries"
    EXECUTION_TERMINATION = "execution_termination"


class Severity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        return _SEVERITY_RANK[self]


_SEVERITY_RANK = {
    Severity.INFO: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}


class Certainty(StrEnum):
    """How sure we are that a *detected* failure is real.

    ``OBSERVED`` — the evidence is directly in the trace (an error status, a
    mismatched argument). ``INFERRED`` — derived by comparing the trace to a
    declared contract. ``WEAK`` — a heuristic that may be a false positive.
    """

    OBSERVED = "observed"
    INFERRED = "inferred"
    WEAK = "weak"


class CauseStatus(StrEnum):
    """How sure we are that a diagnosis names the *cause*.

    Only a successful counterfactual check (replay or regression test) may
    promote a cause to ``CONFIRMED``.
    """

    SUSPECTED = "suspected"
    CONFIRMED = "confirmed"
    INCONCLUSIVE = "inconclusive"


class EvidenceKind(StrEnum):
    SPAN_FIELD = "span_field"
    RUN_FIELD = "run_field"
    EVENT = "event"
    EVALUATION = "evaluation"
    CONTRACT = "contract"
    REPLAY = "replay"


class ReplayMode(StrEnum):
    RECORDED = "recorded"
    MOCKED = "mocked"
    LIVE = "live"


class ReplayStatus(StrEnum):
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    REFUSED = "refused"
    FAILED = "failed"


class OperationMode(StrEnum):
    RECORDED = "recorded"
    MOCKED = "mocked"
    LIVE = "live"
    SKIPPED = "skipped"


class TestStatus(StrEnum):
    __test__ = False  # not a pytest class

    DRAFT = "draft"
    APPROVED = "approved"
    REJECTED = "rejected"


class Relation(StrEnum):
    """How a candidate cause relates to the observed symptom."""

    CAUSAL_ANCESTOR = "causal_ancestor"
    DECLARED_DEPENDENCY = "declared_dependency"
    TEMPORAL_PREDECESSOR = "temporal_predecessor"
    SAME_OPERATION = "same_operation"
    DOWNSTREAM = "downstream"


class AssertionKind(StrEnum):
    TOOL_CALLED = "tool_called"
    TOOL_NOT_CALLED = "tool_not_called"
    TOOL_CALL_COUNT = "tool_call_count"
    TOOL_ARG_EQUALS = "tool_arg_equals"
    TOOL_BEFORE = "tool_before"
    RUN_STATUS = "run_status"
    SPAN_EXISTS = "span_exists"
    OUTPUT_CONTAINS = "output_contains"
    OUTPUT_MATCHES = "output_matches"
    NO_REPLAY_DIVERGENCE = "no_replay_divergence"
    ALL_INPUTS_AVAILABLE = "all_recorded_inputs_available"
