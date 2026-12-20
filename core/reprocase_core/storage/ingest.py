"""JSONL trace ingestion.

The SDK writes append-only JSONL; this module turns one file into the normalized
entities. It is deliberately strict about structure and tolerant about content:
an unknown extra field is preserved, an unknown *schema version* is refused,
because guessing at a record's meaning corrupts every downstream conclusion.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from pydantic import BaseModel, Field

from ..models import (
    SCHEMA_VERSION,
    Artifact,
    ErrorInfo,
    Evaluation,
    Project,
    Run,
    RunMode,
    RunStatus,
    Span,
    SpanEvent,
)
from ..storage.base import Store


class IngestError(Exception):
    """A trace file could not be turned into entities."""


class IngestResult(BaseModel):
    run_id: str
    project: str
    trace_file: str
    span_count: int = 0
    event_count: int = 0
    evaluation_count: int = 0
    artifact_count: int = 0
    warnings: list[str] = Field(default_factory=list)
    skipped: bool = False


class IngestReport(BaseModel):
    results: list[IngestResult] = Field(default_factory=list)
    errors: list[dict[str, str]] = Field(default_factory=list)

    @property
    def run_ids(self) -> list[str]:
        return [r.run_id for r in self.results if not r.skipped]


def _ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def parse_trace_file(path: str | Path) -> dict[str, Any]:
    """Read a trace file into raw record groups. Raises :class:`IngestError`."""
    path = Path(path)
    if not path.exists():
        raise IngestError(f"trace file not found: {path}")

    groups: dict[str, Any] = {
        "project": None,
        "run_start": None,
        "run_end": None,
        "spans": [],
        "events": [],
        "evaluations": [],
        "artifacts": [],
        "warnings": [],
    }

    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as err:
                groups["warnings"].append(f"line {lineno}: unparseable record ({err})")
                continue

            version = record.get("schema_version")
            if isinstance(version, int) and version > SCHEMA_VERSION:
                raise IngestError(
                    f"{path.name}: record on line {lineno} has schema_version {version}, "
                    f"but this build understands up to {SCHEMA_VERSION}. Upgrade the analysis "
                    f"engine or downgrade the SDK; records are not silently reinterpreted."
                )

            kind = record.get("type")
            data = record.get("data") or {}
            seq = record.get("seq", 0)
            # Child records inherit the run id from the envelope so that each
            # entity is self-describing once persisted.
            data.setdefault("run_id", record.get("run_id"))
            groups["project"] = groups["project"] or record.get("project")

            if kind == "run_start":
                groups["run_start"] = {**data, "_seq": seq}
            elif kind == "run_end":
                groups["run_end"] = {**data, "_seq": seq}
            elif kind == "span":
                groups["spans"].append({**data, "seq": seq})
            elif kind == "event":
                groups["events"].append({**data, "seq": seq})
            elif kind == "evaluation":
                groups["evaluations"].append({**data, "seq": seq})
            elif kind == "artifact":
                groups["artifacts"].append({**data, "seq": seq})
            elif kind == "instrumentation_error":
                groups["warnings"].append(f"instrumentation error: {data.get('message')}")
            else:
                groups["warnings"].append(f"line {lineno}: unknown record type {kind!r}")

    if groups["run_start"] is None:
        raise IngestError(f"{path.name}: no run_start record; cannot identify the run")
    return groups


def ingest_trace_file(
    path: str | Path,
    store: Store,
    *,
    replace: bool = True,
) -> IngestResult:
    """Ingest one trace file into ``store``."""
    path = Path(path)
    groups = parse_trace_file(path)
    start = groups["run_start"]
    end = groups["run_end"] or {}
    warnings: list[str] = list(groups["warnings"])

    run_id = start.get("id")
    if not run_id:
        raise IngestError(f"{path.name}: run_start has no id")

    if not replace and store.get_run(run_id) is not None:
        return IngestResult(
            run_id=run_id,
            project=groups["project"] or "unknown",
            trace_file=str(path),
            skipped=True,
        )

    project: Project = store.ensure_project(groups["project"] or "default")

    status = RunStatus(end.get("status") or "incomplete")
    if not groups["run_end"]:
        status = RunStatus.INCOMPLETE
        warnings.append("no run_end record: the process most likely exited or crashed mid-run")

    error = end.get("error")
    run = Run(
        id=run_id,
        project_id=project.id,
        task=start.get("task") or "",
        status=status,
        mode=RunMode(start.get("mode") or "record"),
        started_at=_ts(start.get("started_at")),
        ended_at=_ts(end["ended_at"]) if end.get("ended_at") else None,
        duration_ms=end.get("duration_ms"),
        input=start.get("input"),
        output=end.get("output"),
        error=ErrorInfo.model_validate(error) if error else None,
        metadata=start.get("metadata") or {},
        contract=start.get("contract"),
        replay_of=start.get("replay_of"),
        agent_version=start.get("agent_version"),
        app_version=start.get("app_version"),
        sdk_version=start.get("sdk_version"),
        trace_file=str(path),
    )

    spans = [Span.model_validate(s) for s in groups["spans"]]
    events = [SpanEvent.model_validate(e) for e in groups["events"]]
    evaluations = [Evaluation.model_validate(e) for e in groups["evaluations"]]
    artifacts = [Artifact.model_validate(a) for a in groups["artifacts"]]

    if not spans:
        warnings.append("trace contains no spans")

    store.save_run(run)
    store.save_spans(spans)
    store.save_events(events)
    store.save_evaluations(evaluations)
    store.save_artifacts(artifacts)

    return IngestResult(
        run_id=run_id,
        project=project.name,
        trace_file=str(path),
        span_count=len(spans),
        event_count=len(events),
        evaluation_count=len(evaluations),
        artifact_count=len(artifacts),
        warnings=warnings,
    )


def iter_trace_files(root: str | Path) -> Iterable[Path]:
    root = Path(root)
    if root.is_file():
        yield root
        return
    yield from sorted(root.rglob("*.jsonl"))


def ingest_directory(root: str | Path, store: Store, *, replace: bool = True) -> IngestReport:
    """Ingest every trace file under ``root``. One bad file does not stop the rest."""
    report = IngestReport()
    for path in iter_trace_files(root):
        try:
            report.results.append(ingest_trace_file(path, store, replace=replace))
        except IngestError as err:
            report.errors.append({"file": str(path), "error": str(err)})
    return report


__all__ = [
    "IngestError",
    "IngestReport",
    "IngestResult",
    "ingest_directory",
    "ingest_trace_file",
    "iter_trace_files",
    "parse_trace_file",
]
