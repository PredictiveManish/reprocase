"""API response schemas.

Explicit models keep the OpenAPI document accurate, which is the API
documentation for this product.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from reprocase_core.models import (
    Diagnosis,
    Evidence,
    Failure,
    RegressionTest,
    ReplaySession,
    Run,
    RunSummary,
    Span,
)


class ProjectOut(BaseModel):
    id: str
    name: str
    run_count: int = 0
    failure_count: int = 0


class SpanNodeOut(BaseModel):
    span: Span
    depth: int
    orphan: bool = False
    children: list["SpanNodeOut"] = Field(default_factory=list)


SpanNodeOut.model_rebuild()


class RunListOut(BaseModel):
    runs: list[RunSummary]


class RunDetailOut(BaseModel):
    run: Run
    project: str | None = None
    tree: list[SpanNodeOut]
    failures: list[Failure]
    diagnosis: Diagnosis | None = None
    evidence: list[Evidence]
    tool_sequence: list[str]
    graph_warnings: list[str] = Field(default_factory=list)
    replays: list[ReplaySession] = Field(default_factory=list)
    tests: list[RegressionTest] = Field(default_factory=list)


class AnalysisOut(BaseModel):
    run_id: str
    failure_count: int
    failures: list[Failure]
    diagnosis: Diagnosis | None = None
    evidence: list[Evidence]
    notes: list[str] = Field(default_factory=list)
    duration_ms: float | None = None


class IngestRequest(BaseModel):
    path: str = Field(description="Trace file or directory to ingest")
    replace: bool = True


class IngestOut(BaseModel):
    ingested: list[dict[str, Any]]
    errors: list[dict[str, str]]
    analyzed: list[str] = Field(default_factory=list)


class ReplayRequest(BaseModel):
    mode: str = Field(default="mocked", description="recorded | mocked | live")
    approved_tools: list[str] = Field(
        default_factory=list,
        description="Operations whose external side effects you explicitly approve",
    )
    agent_variant: str | None = None


class ReplayOut(BaseModel):
    session: ReplaySession
    replayed_run_id: str | None = None
    reproduced: bool | None = None
    is_reproduction: bool
    failures: list[Failure] = Field(default_factory=list)
    graph_summary: dict[str, Any] = Field(default_factory=dict)
    diagnosis: Diagnosis | None = None


class RegressionOut(BaseModel):
    test: RegressionTest


class ApproveRequest(BaseModel):
    approved_by: str = "developer"


class RunTestRequest(BaseModel):
    agent_variant: str | None = None


class TargetOut(BaseModel):
    project: str
    agent_module: str
    agent_entry: str
    tools_factory: str | None = None
