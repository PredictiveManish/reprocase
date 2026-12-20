"""Persisted entities.

Storage is document-oriented over SQLite (a typed column set for querying plus
the full JSON payload for round-trip fidelity). See ``docs/data-model.md`` for
why, and for the field-by-field contract.

Every persisted record carries ``schema_version``. Ingest refuses a record whose
major version it does not understand rather than guessing.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .enums import (
    AssertionKind,
    CauseStatus,
    Certainty,
    EvidenceKind,
    FailureCategory,
    OperationMode,
    Relation,
    ReplayMode,
    ReplayStatus,
    RunMode,
    RunStatus,
    Severity,
    SpanKind,
    SpanStatus,
    TestStatus,
)

SCHEMA_VERSION = 1


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Record(BaseModel):
    """Base for persisted entities.

    ``validate_assignment`` matters: these objects are mutated by the analysis
    engine (a diagnosis is confirmed, a test is approved). Without it, assigning
    a string to a ``datetime`` field silently stores the string and only fails
    later, at the storage layer, where the cause is invisible.
    """

    model_config = ConfigDict(
        extra="allow", populate_by_name=True, use_enum_values=False, validate_assignment=True
    )

    schema_version: int = SCHEMA_VERSION


# ---------------
# Execution records
# ---------------
class ErrorInfo(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: str
    message: str = ""
    module: str | None = None
    stack: str | None = None
    retryable: bool | None = None


class ModelInfo(BaseModel):
    model_config = ConfigDict(extra="allow")

    provider: str | None = None
    name: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    usage: dict[str, Any] = Field(default_factory=dict)


class Project(Record):
    id: str
    name: str
    created_at: datetime = Field(default_factory=utcnow)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Span(Record):
    id: str
    run_id: str
    parent_span_id: str | None = None
    name: str
    kind: SpanKind = SpanKind.CUSTOM
    status: SpanStatus = SpanStatus.OK
    started_at: datetime
    ended_at: datetime | None = None
    duration_ms: float | None = None
    seq: int = 0
    input: Any = None
    output: Any = None
    error: ErrorInfo | None = None
    tool_name: str | None = None
    tool_args: Any = None
    tool_response: Any = None
    attempt: int = 1
    retries: int = 0
    side_effect: bool = False
    model: ModelInfo | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)

    @property
    def is_tool(self) -> bool:
        return self.kind == SpanKind.TOOL or self.tool_name is not None

    @property
    def failed(self) -> bool:
        return self.status == SpanStatus.ERROR or self.error is not None

    @property
    def operation(self) -> str:
        """Stable operation identity used for matching across runs."""
        return self.tool_name or self.name


class Run(Record):
    id: str
    project_id: str
    task: str = ""
    status: RunStatus = RunStatus.OK
    mode: RunMode = RunMode.RECORD
    started_at: datetime
    ended_at: datetime | None = None
    duration_ms: float | None = None
    input: Any = None
    output: Any = None
    error: ErrorInfo | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    contract: dict[str, Any] | None = None
    replay_of: str | None = None
    agent_version: str | None = None
    app_version: str | None = None
    sdk_version: str | None = None
    trace_file: str | None = None
    ingested_at: datetime = Field(default_factory=utcnow)


class RunSummary(BaseModel):
    """Row shape for the runs list. ``failure_count`` is computed, never stored."""

    id: str
    project_id: str
    task: str
    status: RunStatus
    mode: RunMode
    duration_ms: float | None
    started_at: datetime
    failure_count: int = 0
    replay_of: str | None = None


class SpanEvent(Record):
    id: str
    run_id: str
    span_id: str | None = None
    type: str
    timestamp: datetime
    seq: int = 0
    payload: Any = None


class Artifact(Record):
    id: str
    run_id: str
    span_id: str | None = None
    kind: str = "file"
    name: str | None = None
    size: int | None = None
    path: str | None = None
    seq: int = 0


class Evaluation(Record):
    id: str
    run_id: str
    span_id: str | None = None
    name: str
    passed: bool
    score: float | None = None
    details: Any = None
    timestamp: datetime = Field(default_factory=utcnow)
    seq: int = 0


# ---------------
# Analysis records
# ---------------
class Evidence(Record):
    """A pointer to one inspectable fact in the trace.

    ``locator`` is a dotted path into the referenced record (for example
    ``tool_args.transaction_id``); ``excerpt`` is the observed value, already
    redacted by the SDK. A diagnosis that cannot cite evidence is not a
    diagnosis.
    """

    id: str
    run_id: str
    kind: EvidenceKind
    description: str
    span_id: str | None = None
    event_id: str | None = None
    evaluation_id: str | None = None
    locator: str | None = None
    excerpt: Any = None
    created_at: datetime = Field(default_factory=utcnow)


class Failure(Record):
    id: str
    run_id: str
    span_id: str | None = None
    category: FailureCategory
    severity: Severity = Severity.MEDIUM
    certainty: Certainty = Certainty.OBSERVED
    detection_method: str
    title: str
    detail: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)


class CauseCandidate(BaseModel):
    model_config = ConfigDict(extra="allow")

    span_id: str | None = None
    operation: str | None = None
    failure_id: str | None = None
    category: FailureCategory | None = None
    title: str = ""
    relation: Relation = Relation.TEMPORAL_PREDECESSOR
    score: float = 0.0
    evidence_ids: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)


class Verification(BaseModel):
    """The counterfactual check that promotes a suspicion to a confirmed cause."""

    model_config = ConfigDict(extra="allow")

    method: Literal["replay", "regression_test", "none"] = "none"
    passed: bool = False
    replay_session_id: str | None = None
    regression_test_id: str | None = None
    detail: str = ""


class Diagnosis(Record):
    id: str
    run_id: str
    symptom_failure_id: str | None = None
    symptom: str = ""
    symptom_span_id: str | None = None
    earliest_divergence_span_id: str | None = None
    earliest_divergence: str | None = None
    cause_status: CauseStatus = CauseStatus.INCONCLUSIVE
    confidence: float = 0.0
    candidates: list[CauseCandidate] = Field(default_factory=list)
    primary_cause: CauseCandidate | None = None
    downstream_impact: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    temporal_only: bool = False
    narrative: str | None = None
    verification: Verification | None = None
    created_at: datetime = Field(default_factory=utcnow)


class ReplayOperation(BaseModel):
    model_config = ConfigDict(extra="allow")

    span_id: str | None = None
    name: str
    operation: str | None = None
    mode: OperationMode = OperationMode.RECORDED
    executed: bool = False
    approved: bool = False
    matched_recording: bool | None = None
    divergence: str | None = None
    note: str | None = None
    recorded_side_effect: bool = False


class ReplaySession(Record):
    id: str
    run_id: str
    mode: ReplayMode
    status: ReplayStatus = ReplayStatus.COMPLETED
    started_at: datetime = Field(default_factory=utcnow)
    ended_at: datetime | None = None
    duration_ms: float | None = None
    operations: list[ReplayOperation] = Field(default_factory=list)
    replayed_run_id: str | None = None
    reproduced: bool | None = None
    reproduction_of_failure_id: str | None = None
    missing_inputs: list[str] = Field(default_factory=list)
    divergences: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""
    is_reproduction: bool = False
    policy: dict[str, Any] = Field(default_factory=dict)


class TestAssertion(BaseModel):
    __test__ = False  # not a pytest class

    model_config = ConfigDict(extra="allow")

    kind: AssertionKind
    tool: str | None = None
    arg: str | None = None
    expected: Any = None
    count: int | None = None
    text: str | None = None
    pattern: str | None = None
    first: str | None = None
    second: str | None = None
    reason: str = ""
    when: dict[str, Any] | None = None


class TestSpec(BaseModel):
    """Everything needed to render a test, independent of the template."""

    model_config = ConfigDict(extra="allow")

    name: str
    description: str = ""
    agent_module: str
    agent_entry: str
    task: str
    agent_kwargs: dict[str, Any] = Field(default_factory=dict)
    mocks: list[dict[str, Any]] = Field(default_factory=list)
    assertions: list[TestAssertion] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class TestResult(BaseModel):
    __test__ = False  # not a pytest class

    model_config = ConfigDict(extra="allow")

    passed: bool
    exit_code: int | None = None
    duration_ms: float | None = None
    run_at: datetime = Field(default_factory=utcnow)
    agent_variant: str | None = None
    stdout_tail: str = ""
    note: str = ""


class RegressionTest(Record):
    id: str
    failure_id: str
    run_id: str
    name: str
    status: TestStatus = TestStatus.DRAFT
    code: str = ""
    spec: TestSpec
    origin: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)
    approved_at: datetime | None = None
    approved_by: str | None = None
    last_result: TestResult | None = None
    results: list[TestResult] = Field(default_factory=list)
