"""Turn a verified failure into an editable regression test.

Generation is deterministic: the test is rendered from structured evidence
(contract assertions, failure attributes, recorded tool calls), never from a
model's prose. Every generated test is a **draft** — it must be approved by a
developer before it is written to disk or run in CI.

What a generated test is allowed to claim:

* it reproduces the *conditions* of the failure (task, scenario, recorded calls);
* it asserts the behaviour the run contract says was required.

What it does not claim: that it passes. That is measured, not asserted — see
:mod:`.runner`.
"""

from __future__ import annotations

import pprint
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

from pydantic import BaseModel, Field

from ..models import (
    AssertionKind,
    ContractAssertion,
    ExecutionGraph,
    Failure,
    FailureCategory,
    Run,
    RunContract,
    TestAssertion,
    TestSpec,
    RegressionTest,
    Severity,
    TestStatus,
    ToolContract,
)
from ..replay.recorded import recorded_tool_calls


class GenerationConfig(BaseModel):
    """Where the generated test should import the application from."""

    agent_module: str
    agent_entry: str
    tools_factory: str | None = None
    use_scenario: bool = True
    project: str = "regression"


class RegressionGenerator:
    def __init__(self, config: GenerationConfig) -> None:
        self.config = config

    # -- entry point -
    def generate(
        self,
        failure: Failure,
        run: Run,
        graph: ExecutionGraph,
        diagnosis: Any = None,
    ) -> RegressionTest:
        contract = RunContract.model_validate(run.contract) if run.contract else None
        operation = self._operation(failure, graph, diagnosis)
        assertions, notes = self._derive_assertions(failure, run, graph, contract, operation)

        scenario = None
        if isinstance(run.input, dict):
            scenario = run.input.get("scenario")
        mode = "scenario" if (self.config.use_scenario and scenario and self.config.tools_factory) else "mocks"

        name = "test_" + _slug(operation or failure.title)
        spec = TestSpec(
            name=name,
            description=_expected_behaviour(failure, contract, operation),
            agent_module=self.config.agent_module,
            agent_entry=self.config.agent_entry,
            task=run.task,
            agent_kwargs={"scenario": scenario} if mode == "scenario" and scenario else {},
            mocks=recorded_tool_calls(graph),
            assertions=assertions,
            notes=notes,
        )
        code = render_test(spec, mode=mode, tools_factory=self.config.tools_factory, origin={
            "run_id": run.id,
            "failure_id": failure.id,
            "category": str(failure.category),
            "detection_method": failure.detection_method,
            "operation": operation,
            "symptom": failure.title,
        })

        return RegressionTest(
            id="test_" + uuid.uuid4().hex[:12],
            failure_id=failure.id,
            run_id=run.id,
            name=name,
            status=TestStatus.DRAFT,
            code=code,
            spec=spec,
            origin={
                "run_id": run.id,
                "failure_id": failure.id,
                "category": str(failure.category),
                "detection_method": failure.detection_method,
                "span_id": failure.span_id,
                "operation": operation,
                "symptom": failure.title,
                "expected_behaviour": spec.description,
                "diagnosis_id": getattr(diagnosis, "id", None),
                "cause_status": str(getattr(diagnosis, "cause_status", "") or ""),
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "generation_mode": mode,
            },
        )

    # -- internals ---
    def _operation(self, failure: Failure, graph: ExecutionGraph, diagnosis: Any) -> str | None:
        if failure.span_id:
            span = graph.span(failure.span_id)
            if span is not None:
                return span.operation
        expected = failure.attributes.get("expected_tool")
        if expected:
            return str(expected)
        primary = getattr(diagnosis, "primary_cause", None) if diagnosis is not None else None
        return getattr(primary, "operation", None) if primary is not None else None

    def _derive_assertions(
        self,
        failure: Failure,
        run: Run,
        graph: ExecutionGraph,
        contract: RunContract | None,
        operation: str | None,
    ) -> tuple[list[TestAssertion], list[str]]:
        out: list[TestAssertion] = []
        notes: list[str] = []
        category = FailureCategory(failure.category)
        side_effects = [t.name for t in (contract.tools if contract else []) if t.side_effects]

        if category == FailureCategory.FAILED_ASSERTION:
            assertion_name = failure.attributes.get("assertion")
            declared = _find_assertion(contract, assertion_name)
            if declared is not None:
                out.append(_from_contract_assertion(declared))
            else:
                notes.append(
                    f"assertion {assertion_name!r} was recorded by the application; its predicate "
                    "cannot be reconstructed automatically — add the check you expect here"
                )

        elif category in (FailureCategory.TOOL_TIMEOUT, FailureCategory.TOOL_EXECUTION_ERROR):
            if operation:
                out.append(
                    TestAssertion(
                        kind=AssertionKind.TOOL_CALLED,
                        tool=operation,
                        reason="the operation must be retried or recovered, not skipped",
                    )
                )

        elif category in (FailureCategory.INVALID_OUTPUT_SCHEMA, FailureCategory.INVALID_TOOL_ARGUMENTS):
            for tool_name in side_effects:
                out.append(
                    TestAssertion(
                        kind=AssertionKind.TOOL_NOT_CALLED,
                        tool=tool_name,
                        reason="a malformed payload must fail closed, not reach a side effect",
                    )
                )

        elif category == FailureCategory.MISSING_EXPECTED_TOOL_CALL:
            expected = failure.attributes.get("expected_tool") or operation
            if expected:
                out.append(
                    TestAssertion(
                        kind=AssertionKind.TOOL_CALLED,
                        tool=str(expected),
                        reason="the contract requires this operation to run",
                    )
                )

        elif category == FailureCategory.UNEXPECTED_STATE_TRANSITION:
            prerequisite = failure.attributes.get("prerequisite")
            if prerequisite and operation:
                out.append(
                    TestAssertion(
                        kind=AssertionKind.TOOL_BEFORE,
                        first=str(prerequisite),
                        second=operation,
                        reason="the prerequisite must run before the operation",
                    )
                )

        elif category == FailureCategory.REPEATED_RETRIES:
            count = failure.attributes.get("limit")
            if operation:
                out.append(
                    TestAssertion(
                        kind=AssertionKind.TOOL_CALL_COUNT,
                        tool=operation,
                        count=int(count) if isinstance(count, int) else 1,
                        reason="repeating this operation repeats its side effect",
                    )
                )

        elif category == FailureCategory.MISSING_TASK_COMPLETION:
            required = failure.attributes.get("required_final_span") or (
                contract.required_final_span if contract else None
            )
            if required:
                out.append(
                    TestAssertion(
                        kind=AssertionKind.SPAN_EXISTS,
                        tool=str(required),
                        reason="the task is not complete until this operation runs",
                    )
                )

        # Every generated test also pins the outcome of the run itself, unless a
        # more specific "must not happen" assertion already covers it.
        if not any(a.kind == AssertionKind.TOOL_NOT_CALLED for a in out):
            out.append(
                TestAssertion(
                    kind=AssertionKind.RUN_STATUS,
                    expected="ok",
                    reason="the fixed agent must complete without raising",
                )
            )
        elif str(run.status) == "error":
            out.append(
                TestAssertion(
                    kind=AssertionKind.RUN_STATUS,
                    expected="ok",
                    reason="the original run crashed; the fixed agent must complete",
                )
            )

        if not out:
            notes.append(
                "no assertion could be derived from this failure; the test only reproduces the "
                "conditions and needs a human-authored expectation"
            )
        return _dedupe(out), notes


#: Categories whose expectation can be written as a concrete assertion.
_SPECIFIC_CATEGORIES = {
    FailureCategory.TOOL_TIMEOUT,
    FailureCategory.TOOL_EXECUTION_ERROR,
    FailureCategory.INVALID_OUTPUT_SCHEMA,
    FailureCategory.INVALID_TOOL_ARGUMENTS,
    FailureCategory.MISSING_EXPECTED_TOOL_CALL,
    FailureCategory.UNEXPECTED_STATE_TRANSITION,
    FailureCategory.REPEATED_RETRIES,
    FailureCategory.MISSING_TASK_COMPLETION,
}


def assertion_specificity(failure: Failure, contract: RunContract | None) -> int:
    """How specific a test generated from this failure can be.

    3 = a declared contract assertion (exactly the expected behaviour);
    2 = a category rule with a concrete expectation;
    1 = only "the run should not crash".
    """
    if FailureCategory(failure.category) == FailureCategory.FAILED_ASSERTION:
        if _find_assertion(contract, failure.attributes.get("assertion")) is not None:
            return 3
        return 1
    if FailureCategory(failure.category) in _SPECIFIC_CATEGORIES:
        return 2
    return 1


def select_failure(
    failures: Sequence[Failure], contract: RunContract | None
) -> Failure | None:
    """Pick the failure that produces the most useful test.

    A recorded evaluation whose predicate we cannot recover generates a test
    that only checks "did not crash" — better to encode a failure whose
    expectation is explicit.
    """
    if not failures:
        return None
    return max(
        failures,
        key=lambda f: (assertion_specificity(f, contract), Severity(f.severity).rank),
    )


def _find_assertion(contract: RunContract | None, name: str | None) -> ContractAssertion | None:
    if contract is None or not name:
        return None
    for assertion in contract.assertions:
        if assertion.name == name:
            return assertion
    return None


def _from_contract_assertion(assertion: ContractAssertion) -> TestAssertion:
    return TestAssertion(
        kind=assertion.kind,
        tool=assertion.tool,
        arg=assertion.arg,
        expected=assertion.expected,
        count=assertion.count,
        text=assertion.text,
        pattern=assertion.pattern,
        first=assertion.first,
        second=assertion.second,
        reason=f"declared in the run contract as {assertion.name!r}",
        when=assertion.when,
    )


def _dedupe(assertions: Sequence[TestAssertion]) -> list[TestAssertion]:
    seen: set[tuple] = set()
    out: list[TestAssertion] = []
    for assertion in assertions:
        key = (
            str(assertion.kind),
            assertion.tool,
            assertion.arg,
            repr(assertion.expected),
            assertion.count,
            assertion.text,
            assertion.pattern,
            assertion.first,
            assertion.second,
            repr(assertion.when),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(assertion)
    return out


def _expected_behaviour(
    failure: Failure, contract: RunContract | None, operation: str | None
) -> str:
    category = FailureCategory(failure.category)
    if category == FailureCategory.FAILED_ASSERTION:
        declared = _find_assertion(contract, failure.attributes.get("assertion"))
        if declared is not None:
            return f"{declared.name}: {_describe(declared)}"
    mapping = {
        FailureCategory.TOOL_TIMEOUT: f"{operation} must be retried and the task completed",
        FailureCategory.TOOL_EXECUTION_ERROR: f"{operation} must be recovered from, not skipped",
        FailureCategory.INVALID_OUTPUT_SCHEMA: "a malformed response must not reach a side effect",
        FailureCategory.INVALID_TOOL_ARGUMENTS: "invalid arguments must not reach a side effect",
        FailureCategory.MISSING_EXPECTED_TOOL_CALL: f"{operation} must be called",
        FailureCategory.UNEXPECTED_STATE_TRANSITION: "prerequisites must run before the operation",
        FailureCategory.REPEATED_RETRIES: f"{operation} must run once",
        FailureCategory.MISSING_TASK_COMPLETION: "the task must reach its final operation",
        FailureCategory.EXECUTION_TERMINATION: "the run must complete without raising",
    }
    return mapping.get(category, failure.title)


def _describe(assertion: ContractAssertion) -> str:
    if assertion.kind == AssertionKind.TOOL_ARG_EQUALS:
        return f"{assertion.tool}.{assertion.arg} must equal {assertion.expected!r}"
    if assertion.kind == AssertionKind.OUTPUT_CONTAINS:
        return f"the response must contain {assertion.text!r}"
    if assertion.kind == AssertionKind.OUTPUT_MATCHES:
        return f"the response must match {assertion.pattern!r}"
    if assertion.kind == AssertionKind.TOOL_CALL_COUNT:
        return f"{assertion.tool} must be called {assertion.count} time(s)"
    if assertion.kind == AssertionKind.TOOL_CALLED:
        return f"{assertion.tool} must be called"
    if assertion.kind == AssertionKind.TOOL_NOT_CALLED:
        return f"{assertion.tool} must not be called"
    if assertion.kind == AssertionKind.TOOL_BEFORE:
        return f"{assertion.first} must run before {assertion.second}"
    return f"{assertion.kind} {assertion.expected!r}"


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return slug[:60] or "regression"


# ---------------
# Rendering
# ---------------
def render_test(
    spec: TestSpec,
    *,
    mode: str = "scenario",
    tools_factory: str | None = None,
    origin: dict[str, Any] | None = None,
) -> str:
    """Render a pytest module. Deterministic: same spec, same bytes."""
    origin = origin or {}
    lines: list[str] = []
    lines.append('"""Regression test generated by reprocase.')
    lines.append("")
    lines.append("Origin")
    lines.append("------")
    lines.append(f"run:       {origin.get('run_id', 'unknown')}")
    lines.append(f"failure:   {origin.get('failure_id', 'unknown')}  ({origin.get('category', '')})")
    lines.append(f"detected:  {origin.get('detection_method', '')}")
    lines.append(f"operation: {origin.get('operation')}")
    lines.append(f"symptom:   {origin.get('symptom', '')}")
    lines.append(f"expected:  {spec.description}")
    lines.append("")
    lines.append("This test reproduces the recorded conditions offline: no network, no database,")
    lines.append("no model calls. It is a DRAFT until a developer approves it.")
    lines.append('"""')
    lines.append("")
    lines.append("from __future__ import annotations")
    lines.append("")
    lines.append("from reprocase.assertions import expect, run_scenario, run_with_mocks")
    lines.append(f"from {spec.agent_module} import {spec.agent_entry}")
    if mode == "scenario" and tools_factory:
        module, _, func = tools_factory.partition(":")
        lines.append(f"from {module} import {func}")
    lines.append("")
    lines.append(f"TASK = {spec.task!r}")
    if mode == "scenario":
        lines.append(f"SCENARIO = {spec.agent_kwargs.get('scenario')!r}")
    lines.append("")
    lines.append("#: Tool calls observed in the original run, in order.")
    lines.append("RECORDED_CALLS = " + _literal(spec.mocks))
    lines.append("")
    lines.append("")
    lines.append(f"def {spec.name}() -> None:")
    lines.append(f'    """{spec.description}"""')
    if mode == "scenario" and tools_factory:
        module, _, func = tools_factory.partition(":")
        lines.append("    result = run_scenario(")
        lines.append(f"        agent={spec.agent_entry},")
        lines.append("        task=TASK,")
        lines.append("        scenario=SCENARIO,")
        lines.append(f"        tools_factory={func},")
        lines.append("    )")
    else:
        lines.append("    result = run_with_mocks(")
        lines.append(f"        agent={spec.agent_entry},")
        lines.append("        task=TASK,")
        lines.append("        mocks=RECORDED_CALLS,")
        if spec.agent_kwargs:
            lines.append(f"        agent_kwargs={spec.agent_kwargs!r},")
        lines.append("    )")
    lines.append("")
    for note in spec.notes:
        lines.append(f"    # TODO: {note}")
    if spec.notes:
        lines.append("")
    for assertion in spec.assertions:
        for line in _render_assertion(assertion):
            lines.append(f"    {line}")
    lines.append("")
    return "\n".join(lines)


def _render_assertion(assertion: TestAssertion) -> list[str]:
    body = _render_assertion_body(assertion)
    if not body:
        return []
    if assertion.when:
        guard = _guard_expression(assertion.when)
        if guard is None:
            return [f"# assertion not rendered: unsupported guard {assertion.when!r}"]
        return [f"if {guard}:", f"    {body}"]
    return [body]


def _guard_expression(guard: dict[str, Any]) -> str | None:
    if "tool_called" in guard:
        return f"expect.tool_was_called(result, {str(guard['tool_called'])!r})"
    if "run_status" in guard:
        return f"result.status == {str(guard['run_status'])!r}"
    return None


def _render_assertion_body(assertion: TestAssertion) -> str:
    kind = AssertionKind(assertion.kind)
    if kind == AssertionKind.TOOL_CALLED:
        return f"expect.tool_called(result, {assertion.tool!r})"
    if kind == AssertionKind.TOOL_NOT_CALLED:
        return f"expect.tool_not_called(result, {assertion.tool!r})"
    if kind == AssertionKind.TOOL_CALL_COUNT:
        return f"expect.tool_call_count(result, {assertion.tool!r}, {int(assertion.count or 1)})"
    if kind == AssertionKind.TOOL_ARG_EQUALS:
        return (
            f"expect.tool_arg_equals(result, {assertion.tool!r}, {assertion.arg!r}, "
            f"{assertion.expected!r})"
        )
    if kind == AssertionKind.TOOL_BEFORE:
        return f"expect.tool_before(result, {assertion.first!r}, {assertion.second!r})"
    if kind == AssertionKind.RUN_STATUS:
        if str(assertion.expected) == "ok":
            return "expect.status_ok(result)"
        return f"expect.status_is(result, {str(assertion.expected)!r})"
    if kind == AssertionKind.OUTPUT_CONTAINS:
        return f"expect.output_contains(result, {assertion.text!r})"
    if kind == AssertionKind.OUTPUT_MATCHES:
        return f"expect.output_matches(result, {assertion.pattern!r})"
    if kind == AssertionKind.SPAN_EXISTS:
        return f"expect.span_exists(result, {assertion.tool!r})"
    if kind == AssertionKind.NO_REPLAY_DIVERGENCE:
        return "expect.no_replay_divergence(result)"
    if kind == AssertionKind.ALL_INPUTS_AVAILABLE:
        return "expect.all_recorded_inputs_available(result)"
    return ""


def _literal(value: Any) -> str:
    """Stable Python literal. ``pprint`` keeps dict order and wraps long lines."""
    if not value:
        return "[]"
    text = pprint.pformat(value, width=88, sort_dicts=False)
    return text


__all__ = ["GenerationConfig", "RegressionGenerator", "render_test"]
