"""Declared expectations.

Detection is only deterministic when the expected behaviour is *stated*. These
contracts are recorded by the SDK inside the trace (``run_start.contract``), so
the analysis engine needs no access to application code to know what the run
was supposed to do.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .enums import AssertionKind


class ToolContract(BaseModel):
    """What a tool expects and what it is allowed to do."""

    model_config = ConfigDict(extra="allow")

    name: str
    required_args: dict[str, str] = Field(default_factory=dict)
    optional_args: dict[str, str] = Field(default_factory=dict)
    output_schema: dict[str, str] | None = None
    side_effects: bool = False
    timeout_ms: int | None = None
    #: When set, a response whose ``ok`` field is falsy is a tool failure.
    ok_field: str | None = None
    #: Fields that must be present in a successful response.
    required_response_fields: list[str] = Field(default_factory=list)

    def argument_names(self) -> set[str]:
        return set(self.required_args) | set(self.optional_args)


class ContractAssertion(BaseModel):
    """A declared expectation about the trajectory or the output."""

    model_config = ConfigDict(extra="allow")

    name: str
    kind: AssertionKind
    tool: str | None = None
    #: Operation whose output the assertion is about (for output assertions).
    span: str | None = None
    arg: str | None = None
    expected: Any = None
    count: int | None = None
    text: str | None = None
    pattern: str | None = None
    first: str | None = None
    second: str | None = None
    severity: str = "medium"
    #: The assertion only applies when this holds. Supported guards:
    #: ``{"tool_called": "process_refund"}``, ``{"run_status": "ok"}``.
    #: Without a guard, an assertion about "the refund amount in the response"
    #: would wrongly fail a run that correctly refused to issue a refund.
    when: dict[str, Any] | None = None


class RunContract(BaseModel):
    """The expected shape of a correct execution."""

    model_config = ConfigDict(extra="allow")

    expected_tools: list[str] = Field(default_factory=list)
    required_final_span: str | None = None
    max_retries: int = 3
    #: Adjacent-tool state machine. ``{"check_eligibility": ["process_refund"]}``
    #: means a refund may only follow an eligibility check.
    allowed_transitions: dict[str, list[str]] = Field(default_factory=dict)
    #: Operations that must never run before their prerequisite.
    requires_before: dict[str, list[str]] = Field(default_factory=dict)
    #: Operations that may run at most N times.
    max_calls: dict[str, int] = Field(default_factory=dict)
    expected_output_contains: list[str] = Field(default_factory=list)
    assertions: list[ContractAssertion] = Field(default_factory=list)
    tools: list[ToolContract] = Field(default_factory=list)

    def tool_contracts(self) -> dict[str, ToolContract]:
        return {t.name: t for t in self.tools}
