"""Deterministic failure rules.

Each rule is a pure function of the reconstructed trace plus the declared
contract. No rule calls a model, and no rule guesses: when the trace does not
contain the fact a rule needs, the rule does not fire.

Rule ids are stable strings written into ``Failure.detection_method`` so that a
result can always be traced back to the code that produced it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from ..models import (
    AssertionKind,
    Certainty,
    ContractAssertion,
    Evaluation,
    ExecutionGraph,
    Failure,
    FailureCategory,
    Run,
    RunContract,
    RunStatus,
    Severity,
    Span,
    SpanStatus,
    ToolContract,
)
from ..reconstruction import duplicate_operations
from .evidence import EvidenceBuilder

RULE_VERSION = "v1"

TIMEOUT_ERROR_TYPES = {
    "timeout",
    "timeouterror",
    "tooltimeout",
    "readtimeout",
    "connecttimeout",
    "asynciotimeouterror",
    "timeoutexception",
    "socket.timeout",
}

_TYPE_NAMES: dict[str, tuple[type, ...]] = {
    "str": (str,),
    "string": (str,),
    "int": (int,),
    "integer": (int,),
    "float": (float, int),
    "number": (int, float),
    "bool": (bool,),
    "boolean": (bool,),
    "dict": (dict,),
    "object": (dict,),
    "list": (list, tuple),
    "array": (list, tuple),
    "any": (object,),
}


def _fail_id() -> str:
    return "fail_" + uuid.uuid4().hex[:12]


def type_matches(value: Any, type_name: str) -> bool:
    expected = _TYPE_NAMES.get(str(type_name).lower())
    if expected is None:
        return True  # unknown type name: do not invent a violation
    if expected == (int,) and isinstance(value, bool):
        return False
    if expected == (bool,) and not isinstance(value, bool):
        return False
    return isinstance(value, expected)


def loose_equal(left: Any, right: Any) -> bool:
    """Compare values the way a developer would: ``103`` equals ``"103"``."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    if isinstance(left, (int, float)) and isinstance(right, str):
        return str(left) == right
    if isinstance(left, str) and isinstance(right, (int, float)):
        return left == str(right)
    return left == right


@dataclass
class RuleContext:
    run: Run
    graph: ExecutionGraph
    contract: RunContract | None
    evidence: EvidenceBuilder
    max_retries: int = 3
    default_tool_timeout_ms: int = 5000
    require_final_span: bool = True
    notes: list[str] = field(default_factory=list)

    # -- helpers -----
    def tool_spans(self) -> list[Span]:
        return self.graph.tool_spans()

    def tool_contract(self, span: Span) -> ToolContract | None:
        if self.contract is None:
            return None
        return self.contract.tool_contracts().get(span.operation)

    def failure(
        self,
        *,
        category: FailureCategory,
        rule: str,
        title: str,
        detail: str,
        evidence_ids: list[str],
        span_id: str | None = None,
        severity: Severity = Severity.MEDIUM,
        certainty: Certainty = Certainty.OBSERVED,
        attributes: dict[str, Any] | None = None,
    ) -> Failure:
        return Failure(
            id=_fail_id(),
            run_id=self.run.id,
            span_id=span_id,
            category=category,
            severity=severity,
            certainty=certainty,
            detection_method=f"rule:{rule}/{RULE_VERSION}",
            title=title,
            detail=detail,
            evidence_ids=[e for e in evidence_ids if e],
            attributes=attributes or {},
        )


Rule = Callable[[RuleContext], list[Failure]]


# ---------------
# 1. Tool execution errors
# ---------------
def rule_tool_execution_error(ctx: RuleContext) -> list[Failure]:
    out: list[Failure] = []
    for span in ctx.tool_spans():
        error = span.error
        is_timeout = error is not None and _looks_like_timeout(error.type, error.message)
        if span.status == SpanStatus.ERROR and error is not None and not is_timeout:
            recovered = _recovered_later(ctx, span)
            out.append(
                ctx.failure(
                    category=FailureCategory.TOOL_EXECUTION_ERROR,
                    rule="tool_execution_error",
                    title=(
                        f"recovered: {span.operation} raised {error.type}"
                        if recovered
                        else f"{span.operation} raised {error.type}"
                    ),
                    detail=error.message,
                    span_id=span.id,
                    severity=Severity.INFO if recovered else Severity.HIGH,
                    certainty=Certainty.OBSERVED,
                    evidence_ids=[
                        ctx.evidence.span_error(span),
                        ctx.evidence.span_tool_args(span),
                    ],
                    attributes={"recovered_by_retry": recovered},
                )
            )
            continue

        contract = ctx.tool_contract(span)
        response = span.tool_response
        if contract and contract.ok_field and isinstance(response, dict):
            ok_value = response.get(contract.ok_field)
            if ok_value is not None and not ok_value:
                out.append(
                    ctx.failure(
                        category=FailureCategory.TOOL_EXECUTION_ERROR,
                        rule="tool_execution_error.ok_field",
                        title=f"{span.operation} reported failure in its response",
                        detail=str(response.get("error") or response),
                        span_id=span.id,
                        severity=Severity.HIGH,
                        certainty=Certainty.OBSERVED,
                        evidence_ids=[
                            ctx.evidence.span_field(
                                span.id,
                                f"tool_response.{contract.ok_field}",
                                f"{span.operation} returned {contract.ok_field}={ok_value!r}",
                                ok_value,
                            ),
                            ctx.evidence.span_response(span),
                        ],
                    )
                )
    return out


# ---------------
# 2. Invalid tool arguments
# ---------------
def rule_invalid_tool_arguments(ctx: RuleContext) -> list[Failure]:
    out: list[Failure] = []
    for span in ctx.tool_spans():
        contract = ctx.tool_contract(span)
        if contract is None:
            continue
        args = span.tool_args if isinstance(span.tool_args, dict) else {}
        if span.tool_args is None:
            args = {}

        missing = [name for name in contract.required_args if name not in args]
        wrong_type = {
            name: {"expected": type_name, "actual": type(args[name]).__name__}
            for name, type_name in contract.required_args.items()
            if name in args and not type_matches(args[name], type_name)
        }
        unexpected = [
            name for name in args if name not in contract.argument_names()
        ] if contract.argument_names() else []

        if missing or wrong_type:
            detail_parts = []
            if missing:
                detail_parts.append(f"missing required arguments: {sorted(missing)}")
            if wrong_type:
                detail_parts.append(f"wrong argument types: {wrong_type}")
            out.append(
                ctx.failure(
                    category=FailureCategory.INVALID_TOOL_ARGUMENTS,
                    rule="invalid_tool_arguments",
                    title=f"{span.operation} called with invalid arguments",
                    detail="; ".join(detail_parts),
                    span_id=span.id,
                    severity=Severity.HIGH,
                    certainty=Certainty.INFERRED,
                    evidence_ids=[
                        ctx.evidence.span_tool_args(span),
                        ctx.evidence.contract(
                            f"tools.{contract.name}.required_args",
                            f"declared arguments for {contract.name}",
                            contract.required_args,
                        ),
                    ],
                    attributes={"missing": missing, "wrong_type": wrong_type, "unexpected": unexpected},
                )
            )
    return out


# ---------------
# 3. Tool timeout
# ---------------
def rule_tool_timeout(ctx: RuleContext) -> list[Failure]:
    out: list[Failure] = []
    for span in ctx.tool_spans():
        contract = ctx.tool_contract(span)
        declared = contract.timeout_ms if contract and contract.timeout_ms else None
        limit = declared or ctx.default_tool_timeout_ms

        error = span.error
        by_error = error is not None and _looks_like_timeout(error.type, error.message)
        by_duration = (
            span.duration_ms is not None
            and declared is not None
            and span.duration_ms > declared
        )
        if not (by_error or by_duration):
            continue
        recovered = _recovered_later(ctx, span)
        if by_error:
            title = f"{span.operation} timed out"
            certainty = Certainty.OBSERVED
        else:
            title = f"{span.operation} exceeded its declared timeout ({span.duration_ms:.0f} ms > {declared} ms)"
            certainty = Certainty.INFERRED
        if recovered:
            title = "recovered: " + title
        out.append(
            ctx.failure(
                category=FailureCategory.TOOL_TIMEOUT,
                rule="tool_timeout",
                title=title,
                detail=(error.message if error else f"duration {span.duration_ms} ms"),
                span_id=span.id,
                severity=Severity.INFO if recovered else Severity.HIGH,
                certainty=certainty,
                evidence_ids=[
                    ctx.evidence.span_timing(span, f"{span.operation} ran for {span.duration_ms} ms"),
                    ctx.evidence.span_error(span),
                    ctx.evidence.contract(
                        f"tools.{span.operation}.timeout_ms",
                        f"declared timeout for {span.operation}",
                        declared,
                    )
                    if declared
                    else ctx.evidence.run_field(
                        "config.default_tool_timeout_ms",
                        "analysis default tool timeout",
                        ctx.default_tool_timeout_ms,
                    ),
                ],
                attributes={
                    "declared_timeout_ms": declared,
                    "limit_used_ms": limit,
                    "recovered_by_retry": recovered,
                },
            )
        )
    return out


# ---------------
# 4. Missing expected tool call
# ---------------
def rule_missing_expected_tool_call(ctx: RuleContext) -> list[Failure]:
    if ctx.contract is None or not ctx.contract.expected_tools:
        return []
    observed = ctx.graph.tool_sequence()
    out: list[Failure] = []
    for expected in ctx.contract.expected_tools:
        if expected in observed:
            continue
        out.append(
            ctx.failure(
                category=FailureCategory.MISSING_EXPECTED_TOOL_CALL,
                rule="missing_expected_tool_call",
                title=f"expected tool {expected!r} was never called",
                detail=f"the run's contract requires {expected!r}; observed tool calls: {observed}",
                severity=Severity.HIGH,
                certainty=Certainty.INFERRED,
                evidence_ids=[
                    ctx.evidence.contract(
                        "expected_tools",
                        f"contract requires tool {expected!r}",
                        ctx.contract.expected_tools,
                    ),
                    ctx.evidence.trajectory("tools that actually ran", observed),
                ],
                attributes={"expected_tool": expected},
            )
        )
    return out


# ---------------
# 5. Invalid output schema
# ---------------
def rule_invalid_output_schema(ctx: RuleContext) -> list[Failure]:
    out: list[Failure] = []
    for span in ctx.tool_spans():
        contract = ctx.tool_contract(span)
        if contract is None:
            continue
        response = span.tool_response
        schema = contract.output_schema
        if span.failed or span.status == SpanStatus.INCOMPLETE:
            # A call that raised or never returned produced no response to
            # validate; that failure is reported by its own rule.
            continue
        if response is None:
            continue

        problems: list[str] = []
        if schema:
            if not isinstance(response, dict):
                problems.append(
                    f"expected an object with {sorted(schema)}, got {type(response).__name__}"
                )
            else:
                for name, type_name in schema.items():
                    if name not in response:
                        problems.append(f"missing field {name!r}")
                    elif not type_matches(response[name], type_name):
                        problems.append(
                            f"field {name!r} expected {type_name}, got {type(response[name]).__name__}"
                        )
        missing_required = [
            f
            for f in contract.required_response_fields
            if not (isinstance(response, dict) and f in response)
        ]
        problems.extend(f"missing required field {f!r}" for f in missing_required)

        if problems:
            out.append(
                ctx.failure(
                    category=FailureCategory.INVALID_OUTPUT_SCHEMA,
                    rule="invalid_output_schema",
                    title=f"{span.operation} returned a malformed response",
                    detail="; ".join(problems),
                    span_id=span.id,
                    severity=Severity.MEDIUM,
                    certainty=Certainty.INFERRED,
                    evidence_ids=[
                        ctx.evidence.span_response(span),
                        ctx.evidence.contract(
                            f"tools.{contract.name}.output_schema",
                            f"declared response schema for {contract.name}",
                            schema or contract.required_response_fields,
                        ),
                    ],
                    attributes={"problems": problems},
                )
            )
    return out


# ---------------
# 6. Failed assertions (recorded evaluations + declared contract assertions)
# ---------------
def rule_failed_assertion(ctx: RuleContext) -> list[Failure]:
    out: list[Failure] = []

    for evaluation in ctx.graph.evaluations:
        if evaluation.passed:
            continue
        out.append(
            ctx.failure(
                category=FailureCategory.FAILED_ASSERTION,
                rule="failed_assertion.recorded",
                title=f"assertion {evaluation.name!r} failed",
                detail=_describe_details(evaluation),
                span_id=evaluation.span_id,
                severity=Severity.MEDIUM,
                certainty=Certainty.OBSERVED,
                evidence_ids=[ctx.evidence.evaluation(evaluation)],
                attributes={"assertion": evaluation.name},
            )
        )

    if ctx.contract is None:
        return out

    for assertion in ctx.contract.assertions:
        failure = _check_contract_assertion(ctx, assertion)
        if failure is not None:
            out.append(failure)
    return out


def _guard_satisfied(ctx: RuleContext, guard: dict[str, Any]) -> tuple[bool, str]:
    """Evaluate an assertion guard. Returns (applies, human reason)."""
    if "tool_called" in guard:
        tool = str(guard["tool_called"])
        if tool in ctx.graph.tool_sequence():
            return True, f"{tool} ran"
        return False, f"{tool} never ran"
    if "run_status" in guard:
        expected = str(guard["run_status"])
        return (str(ctx.run.status) == expected), f"run status was {ctx.run.status}"
    return True, "unsupported guard treated as satisfied"


def _check_contract_assertion(ctx: RuleContext, assertion: ContractAssertion) -> Failure | None:
    observed_tools = ctx.graph.tool_sequence()
    if assertion.when:
        applies, reason = _guard_satisfied(ctx, assertion.when)
        if not applies:
            ctx.notes.append(
                f"assertion {assertion.name!r} does not apply to this run ({reason})"
            )
            return None
    #: Output/run assertions can name the operation that produced the output.
    anchor = ctx.graph.find(assertion.span) if assertion.span else None

    # The category names the *nature* of the defect, not the mechanism that
    # caught it: "a required tool never ran" is a missing tool call whether the
    # contract or the trajectory view noticed it first.
    category = {
        AssertionKind.TOOL_CALLED: FailureCategory.MISSING_EXPECTED_TOOL_CALL,
        AssertionKind.TOOL_NOT_CALLED: FailureCategory.UNEXPECTED_STATE_TRANSITION,
    }.get(assertion.kind, FailureCategory.FAILED_ASSERTION)

    def fail(title: str, detail: str, evidence_ids: list[str], span_id: str | None = None) -> Failure:
        return ctx.failure(
            category=category,
            rule=f"failed_assertion.contract.{assertion.kind}",
            title=title,
            detail=detail,
            span_id=span_id,
            severity=Severity(assertion.severity) if assertion.severity else Severity.MEDIUM,
            certainty=Certainty.INFERRED,
            evidence_ids=evidence_ids
            + [
                ctx.evidence.contract(
                    f"assertions.{assertion.name}",
                    f"declared expectation {assertion.name!r}",
                    assertion.model_dump(mode="json"),
                )
            ],
            attributes={
                "assertion": assertion.name,
                "kind": str(assertion.kind),
                # Naming the operation lets a consumer reason about an omission
                # that has no span of its own.
                **({"expected_tool": assertion.tool} if assertion.tool else {}),
            },
        )

    if assertion.kind == AssertionKind.TOOL_CALLED:
        if assertion.tool not in observed_tools:
            return fail(
                f"expected {assertion.tool!r} to be called",
                f"{assertion.name}: {assertion.tool!r} never ran. Observed: {observed_tools}",
                [ctx.evidence.trajectory("tools that actually ran", observed_tools)],
            )
        return None

    if assertion.kind == AssertionKind.TOOL_NOT_CALLED:
        if assertion.tool in observed_tools:
            span = ctx.graph.find(str(assertion.tool))
            return fail(
                f"{assertion.tool!r} must not be called",
                f"{assertion.name}: {assertion.tool!r} ran. Observed: {observed_tools}",
                [ctx.evidence.span_tool_args(span), ctx.evidence.trajectory("tool sequence", observed_tools)],
                span.id if span else None,
            )
        return None

    if assertion.kind == AssertionKind.TOOL_CALL_COUNT:
        actual = observed_tools.count(assertion.tool)
        expected = assertion.count if assertion.count is not None else 1
        if actual != expected:
            span = ctx.graph.find(str(assertion.tool))
            return fail(
                f"{assertion.tool!r} called {actual} time(s), expected {expected}",
                f"{assertion.name}: expected {expected}, observed {actual}. Sequence: {observed_tools}",
                [ctx.evidence.trajectory("tool sequence", observed_tools), ctx.evidence.span_tool_args(span)],
                span.id if span else None,
            )
        return None

    if assertion.kind == AssertionKind.TOOL_ARG_EQUALS:
        spans = ctx.graph.find_all(str(assertion.tool))
        if not spans:
            return fail(
                f"{assertion.tool!r} was never called",
                f"{assertion.name}: no call to {assertion.tool!r}. Observed: {observed_tools}",
                [ctx.evidence.trajectory("tool sequence", observed_tools)],
            )
        values = [((s.tool_args or {}).get(str(assertion.arg)) if isinstance(s.tool_args, dict) else None) for s in spans]
        if any(loose_equal(v, assertion.expected) for v in values):
            return None
        first = spans[0]
        return fail(
            f"{assertion.tool}.{assertion.arg} was {values[0]!r}, expected {assertion.expected!r}",
            f"{assertion.name}: expected {assertion.arg}={assertion.expected!r}, "
            f"observed {values!r} across {len(spans)} call(s)",
            [
                ctx.evidence.span_field(
                    first.id,
                    f"tool_args.{assertion.arg}",
                    f"{assertion.tool}.{assertion.arg} as actually called",
                    values[0],
                ),
                ctx.evidence.span_tool_args(first),
            ],
            first.id,
        )

    if assertion.kind == AssertionKind.TOOL_BEFORE:
        if assertion.first not in observed_tools or assertion.second not in observed_tools:
            return fail(
                f"expected both {assertion.first!r} and {assertion.second!r} to run",
                f"{assertion.name}: observed {observed_tools}",
                [ctx.evidence.trajectory("tool sequence", observed_tools)],
            )
        if observed_tools.index(str(assertion.first)) > observed_tools.index(str(assertion.second)):
            return fail(
                f"{assertion.second!r} ran before {assertion.first!r}",
                f"{assertion.name}: sequence was {observed_tools}",
                [ctx.evidence.trajectory("tool sequence", observed_tools)],
            )
        return None

    if assertion.kind == AssertionKind.RUN_STATUS:
        if str(ctx.run.status) != str(assertion.expected):
            return fail(
                f"run finished with status {ctx.run.status!r}, expected {assertion.expected!r}",
                f"{assertion.name}",
                [
                    ctx.evidence.run_field("status", "run status", str(ctx.run.status)),
                    ctx.evidence.run_field("error", "run error", ctx.run.error.model_dump() if ctx.run.error else None),
                ],
                anchor.id if anchor is not None else None,
            )
        return None

    if assertion.kind in (AssertionKind.OUTPUT_CONTAINS, AssertionKind.OUTPUT_MATCHES):
        import json
        import re

        blob = json.dumps(ctx.run.output, default=str)
        if assertion.kind == AssertionKind.OUTPUT_CONTAINS:
            ok = str(assertion.text or "").lower() in blob.lower()
            expectation = f"output should contain {assertion.text!r}"
        else:
            ok = re.search(str(assertion.pattern or ""), blob) is not None
            expectation = f"output should match {assertion.pattern!r}"
        if not ok:
            return fail(
                expectation,
                f"{assertion.name}: output was {blob[:500]}",
                [ctx.evidence.run_field("output", "final run output", ctx.run.output)]
                + ([ctx.evidence.span_output(anchor)] if anchor is not None else []),
                anchor.id if anchor is not None else None,
            )
        return None

    ctx.notes.append(f"contract assertion {assertion.name!r} uses unsupported kind {assertion.kind}")
    return None


# ---------------
# 7. Unexpected state transition
# ---------------
def rule_unexpected_state_transition(ctx: RuleContext) -> list[Failure]:
    if ctx.contract is None:
        return []
    out: list[Failure] = []
    sequence = ctx.graph.tool_sequence()

    for operation, prerequisites in ctx.contract.requires_before.items():
        if operation not in sequence:
            continue
        position = sequence.index(operation)
        before = sequence[:position]
        for prerequisite in prerequisites:
            if prerequisite not in before:
                span = ctx.graph.find(operation)
                out.append(
                    ctx.failure(
                        category=FailureCategory.UNEXPECTED_STATE_TRANSITION,
                        rule="unexpected_state_transition.requires_before",
                        title=f"{operation!r} ran before its prerequisite {prerequisite!r}",
                        detail=f"tool sequence was {sequence}",
                        span_id=span.id if span else None,
                        severity=Severity.HIGH,
                        certainty=Certainty.INFERRED,
                        evidence_ids=[
                            ctx.evidence.trajectory("tool sequence", sequence),
                            ctx.evidence.span_tool_args(span),
                            ctx.evidence.contract(
                                f"requires_before.{operation}",
                                f"{operation!r} must be preceded by {prerequisite!r}",
                                prerequisites,
                            ),
                        ],
                        attributes={"operation": operation, "prerequisite": prerequisite},
                    )
                )

    for source, allowed in ctx.contract.allowed_transitions.items():
        if source not in sequence:
            continue
        for index in range(len(sequence) - 1):
            if sequence[index] != source:
                continue
            nxt = sequence[index + 1]
            if nxt == source or nxt in allowed:
                continue
            span = ctx.graph.find(nxt)
            out.append(
                ctx.failure(
                    category=FailureCategory.UNEXPECTED_STATE_TRANSITION,
                    rule="unexpected_state_transition.allowed_transitions",
                    title=f"{nxt!r} followed {source!r}, which the contract forbids",
                    detail=f"allowed after {source!r}: {allowed}; sequence was {sequence}",
                    span_id=span.id if span else None,
                    severity=Severity.MEDIUM,
                    certainty=Certainty.INFERRED,
                    evidence_ids=[
                        ctx.evidence.trajectory("tool sequence", sequence),
                        ctx.evidence.contract(
                            f"allowed_transitions.{source}",
                            f"allowed successors of {source!r}",
                            allowed,
                        ),
                    ],
                )
            )
    return out


# ---------------
# 8. Missing task completion
# ---------------
def rule_missing_task_completion(ctx: RuleContext) -> list[Failure]:
    out: list[Failure] = []
    if ctx.contract is not None and ctx.contract.required_final_span:
        required = ctx.contract.required_final_span
        if ctx.graph.find(required) is None:
            out.append(
                ctx.failure(
                    category=FailureCategory.MISSING_TASK_COMPLETION,
                    rule="missing_task_completion.final_span",
                    title=f"run never reached {required!r}",
                    detail=(
                        f"the contract requires a final {required!r} operation; "
                        f"observed spans: {[s.name for s in ctx.graph.walk()]}"
                    ),
                    severity=Severity.HIGH,
                    certainty=Certainty.INFERRED,
                    evidence_ids=[
                        ctx.evidence.contract(
                            "required_final_span",
                            f"contract requires a final {required!r}",
                            required,
                        ),
                        ctx.evidence.trajectory(
                            "spans that ran", [s.name for s in ctx.graph.walk()]
                        ),
                    ],
                    attributes={"required_final_span": required},
                )
            )
        return out

    if ctx.run.status == RunStatus.OK and not ctx.graph.flat:
        out.append(
            ctx.failure(
                category=FailureCategory.MISSING_TASK_COMPLETION,
                rule="missing_task_completion.empty_run",
                title="run reported success but recorded no operations",
                detail="a run with no spans cannot have completed a task",
                severity=Severity.LOW,
                certainty=Certainty.WEAK,
                evidence_ids=[ctx.evidence.run_field("status", "run status", "ok")],
            )
        )
    return out


# ---------------
# 9. Repeated retries / duplicate execution
# ---------------
def rule_repeated_retries(ctx: RuleContext) -> list[Failure]:
    out: list[Failure] = []
    duplicates = duplicate_operations(ctx.graph)
    reported_operations: set[str] = set()

    for operation, span_ids in duplicates.items():
        spans = [ctx.graph.span(i) for i in span_ids]
        spans = [s for s in spans if s is not None]
        if not spans:
            continue
        limit = ctx.max_retries
        declared_limit = ctx.contract.max_calls.get(operation) if ctx.contract else None
        if declared_limit is not None:
            limit = declared_limit
        elif any(s.side_effect for s in spans):
            limit = 1  # a side-effecting operation is allowed once unless declared

        if len(spans) <= limit:
            continue

        side_effect = any(s.side_effect for s in spans)
        reported_operations.add(operation)
        out.append(
            ctx.failure(
                category=FailureCategory.REPEATED_RETRIES,
                rule="repeated_retries.duplicate_execution",
                title=(
                    f"{operation!r} executed {len(spans)} times"
                    + (" (side-effecting operation)" if side_effect else "")
                ),
                detail=(
                    f"allowed at most {limit} call(s)"
                    + (" by the contract" if declared_limit is not None else "")
                    + f"; observed {len(spans)} at spans {span_ids}"
                ),
                span_id=spans[-1].id,
                severity=Severity.CRITICAL if side_effect else Severity.MEDIUM,
                certainty=Certainty.OBSERVED,
                evidence_ids=[
                    ctx.evidence.span_field(
                        spans[-1].id,
                        "tool_args",
                        f"{operation} call #{len(spans)}",
                        spans[-1].tool_args,
                    ),
                    ctx.evidence.trajectory("tool sequence", ctx.graph.tool_sequence()),
                ]
                + (
                    [
                        ctx.evidence.contract(
                            f"max_calls.{operation}",
                            f"declared call limit for {operation}",
                            declared_limit,
                        )
                    ]
                    if declared_limit is not None
                    else []
                ),
                attributes={
                    "operation": operation,
                    "count": len(spans),
                    "limit": limit,
                    "side_effect": side_effect,
                },
            )
        )

    # Explicit retry counters recorded by the SDK, on any operation.
    for span in ctx.tool_spans():
        if span.operation in reported_operations:
            continue
        if span.retries >= ctx.max_retries or span.attempt > ctx.max_retries:
            out.append(
                ctx.failure(
                    category=FailureCategory.REPEATED_RETRIES,
                    rule="repeated_retries.retry_counter",
                    title=f"{span.operation!r} retried {span.retries} time(s)",
                    detail=f"attempt={span.attempt}, retries={span.retries}, threshold={ctx.max_retries}",
                    span_id=span.id,
                    severity=Severity.MEDIUM,
                    certainty=Certainty.OBSERVED,
                    evidence_ids=[
                        ctx.evidence.span_field(
                            span.id,
                            "retries",
                            "retry counter recorded by the SDK",
                            {"attempt": span.attempt, "retries": span.retries},
                        )
                    ],
                    attributes={"operation": span.operation, "retries": span.retries},
                )
            )
    return out


# ---------------
# 10. Execution termination
# ---------------
def rule_execution_termination(ctx: RuleContext) -> list[Failure]:
    out: list[Failure] = []
    if ctx.run.status in (RunStatus.ERROR, RunStatus.INCOMPLETE, RunStatus.CANCELLED):
        severity = {
            RunStatus.ERROR: Severity.CRITICAL,
            RunStatus.INCOMPLETE: Severity.HIGH,
            RunStatus.CANCELLED: Severity.MEDIUM,
        }[ctx.run.status]
        evidence = [
            ctx.evidence.run_field("status", "run status", str(ctx.run.status)),
        ]
        if ctx.run.error:
            evidence.append(
                ctx.evidence.run_field(
                    "error",
                    f"run raised {ctx.run.error.type}: {ctx.run.error.message}",
                    {"type": ctx.run.error.type, "message": ctx.run.error.message},
                )
            )
        last = ctx.graph.walk()[-1] if ctx.graph.flat else None
        if last is not None:
            evidence.append(ctx.evidence.span_timing(last, f"last operation was {last.name}"))
        out.append(
            ctx.failure(
                category=FailureCategory.EXECUTION_TERMINATION,
                rule="execution_termination.run_status",
                title=f"run ended with status {ctx.run.status!r}",
                detail=(ctx.run.error.message if ctx.run.error else "run did not finish cleanly"),
                severity=severity,
                certainty=Certainty.OBSERVED,
                evidence_ids=evidence,
                attributes={"run_status": str(ctx.run.status)},
            )
        )

    for span in ctx.graph.walk():
        if span.status == SpanStatus.INCOMPLETE:
            out.append(
                ctx.failure(
                    category=FailureCategory.EXECUTION_TERMINATION,
                    rule="execution_termination.incomplete_span",
                    title=f"{span.name!r} never finished",
                    detail="the span has no end record; the process likely exited mid-operation",
                    span_id=span.id,
                    severity=Severity.HIGH,
                    certainty=Certainty.OBSERVED,
                    evidence_ids=[ctx.evidence.span_timing(span)],
                )
            )
    return out


# ---------------
def _recovered_later(ctx: RuleContext, span: Span) -> bool:
    """Did a later attempt of the same operation succeed?

    A transient error the agent retried past did not break the run. It is still
    recorded — it is useful evidence — but at ``INFO`` severity, so it is not
    presented as a failure that stopped the task.
    """
    for other in ctx.tool_spans():
        if other.id == span.id or other.operation != span.operation:
            continue
        if other.attempt <= span.attempt:
            continue
        if other.status == SpanStatus.OK and other.error is None:
            return True
    return False


def _looks_like_timeout(error_type: str, message: str) -> bool:
    if error_type.lower() in TIMEOUT_ERROR_TYPES:
        return True
    text = f"{error_type} {message}".lower()
    return "timed out" in text or "timeout" in text


def _describe_details(evaluation: Evaluation) -> str:
    if evaluation.details is None:
        return "assertion recorded as failed with no details"
    return str(evaluation.details)


ALL_RULES: dict[str, Rule] = {
    "tool_execution_error": rule_tool_execution_error,
    "invalid_tool_arguments": rule_invalid_tool_arguments,
    "tool_timeout": rule_tool_timeout,
    "missing_expected_tool_call": rule_missing_expected_tool_call,
    "invalid_output_schema": rule_invalid_output_schema,
    "failed_assertion": rule_failed_assertion,
    "unexpected_state_transition": rule_unexpected_state_transition,
    "missing_task_completion": rule_missing_task_completion,
    "repeated_retries": rule_repeated_retries,
    "execution_termination": rule_execution_termination,
}
