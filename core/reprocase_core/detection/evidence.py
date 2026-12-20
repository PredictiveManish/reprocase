"""Evidence construction.

Every failure and every diagnosis must point at something a developer can open.
This module is the only place evidence records are created, which keeps the
"no evidence, no claim" rule enforceable in one place.
"""

from __future__ import annotations

import uuid
from typing import Any

from ..models import Evidence, EvidenceKind


def _new_id() -> str:
    return "evd_" + uuid.uuid4().hex[:12]


class EvidenceBuilder:
    """Accumulates evidence for one analysis pass."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.items: list[Evidence] = []

    def _add(self, **kwargs: Any) -> str:
        evidence = Evidence(id=_new_id(), run_id=self.run_id, **kwargs)
        self.items.append(evidence)
        return evidence.id

    # -- span-backed --
    def span_field(
        self,
        span_id: str | None,
        locator: str,
        description: str,
        excerpt: Any = None,
        kind: EvidenceKind = EvidenceKind.SPAN_FIELD,
    ) -> str:
        return self._add(
            kind=kind,
            span_id=span_id,
            locator=locator,
            description=description,
            excerpt=excerpt,
        )

    def span_error(self, span: Any, description: str | None = None) -> str | None:
        if span is None or not span.error:
            return None
        return self.span_field(
            span.id,
            "error",
            description or f"{span.name} raised {span.error.type}: {span.error.message}",
            {"type": span.error.type, "message": span.error.message},
        )

    def span_tool_args(self, span: Any, description: str | None = None) -> str | None:
        if span is None:
            return None
        return self.span_field(
            span.id,
            "tool_args",
            description or f"arguments passed to {span.operation}",
            span.tool_args,
        )

    def span_output(self, span: Any, description: str | None = None) -> str | None:
        if span is None:
            return None
        return self.span_field(
            span.id, "output", description or f"output of {span.name}", span.output
        )

    def span_response(self, span: Any, description: str | None = None) -> str | None:
        if span is None:
            return None
        return self.span_field(
            span.id,
            "tool_response",
            description or f"response returned by {span.operation}",
            span.tool_response,
        )

    def span_timing(self, span: Any, description: str | None = None) -> str | None:
        if span is None:
            return None
        return self.span_field(
            span.id,
            "duration_ms",
            description or f"{span.name} took {span.duration_ms} ms",
            {"duration_ms": span.duration_ms, "started_at": span.started_at.isoformat()},
        )

    # -- run-backed ---
    def run_field(self, locator: str, description: str, excerpt: Any = None) -> str:
        return self._add(
            kind=EvidenceKind.RUN_FIELD,
            locator=locator,
            description=description,
            excerpt=excerpt,
        )

    def trajectory(self, description: str, sequence: list[str]) -> str:
        return self._add(
            kind=EvidenceKind.RUN_FIELD,
            locator="trajectory.tool_sequence",
            description=description,
            excerpt=sequence,
        )

    def contract(self, locator: str, description: str, excerpt: Any = None) -> str:
        return self._add(
            kind=EvidenceKind.CONTRACT,
            locator=locator,
            description=description,
            excerpt=excerpt,
        )

    def evaluation(self, evaluation: Any, description: str | None = None) -> str:
        return self._add(
            kind=EvidenceKind.EVALUATION,
            span_id=evaluation.span_id,
            evaluation_id=evaluation.id,
            locator=f"evaluation.{evaluation.name}",
            description=description or f"recorded assertion {evaluation.name!r} failed",
            excerpt={"passed": evaluation.passed, "details": evaluation.details},
        )

    def event(self, event: Any, description: str | None = None) -> str:
        return self._add(
            kind=EvidenceKind.EVENT,
            span_id=event.span_id,
            event_id=event.id,
            locator=f"event.{event.type}",
            description=description or f"event {event.type!r}",
            excerpt=event.payload,
        )

    def replay(self, session_id: str, description: str, excerpt: Any = None) -> str:
        return self._add(
            kind=EvidenceKind.REPLAY,
            locator=f"replay.{session_id}",
            description=description,
            excerpt=excerpt,
        )


__all__ = ["EvidenceBuilder"]
