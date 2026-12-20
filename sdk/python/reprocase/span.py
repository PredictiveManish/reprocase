"""Span: one observed operation inside a run.

A span buffers its fields in memory and writes exactly one record when it
closes. That keeps overhead to one JSON encode per operation and makes the
common failure mode (an exception escaping the block) still produce a complete
span with ``status="error"`` and the exception attached.
"""

from __future__ import annotations

import time
import traceback
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Mapping

from .ids import new_event_id, new_span_id

if TYPE_CHECKING:  # pragma: no cover
    from .run import Run

_MISSING = object()

SPAN_KINDS = ("agent", "tool", "model", "decision", "custom")
SPAN_STATUSES = ("ok", "error", "cancelled", "incomplete")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def exception_info(exc: BaseException, *, max_frames: int = 20) -> dict[str, Any]:
    """Structured exception data. Locals are never captured."""
    frames = traceback.format_exception(type(exc), exc, exc.__traceback__, limit=max_frames)
    return {
        "type": type(exc).__name__,
        "message": str(exc),
        "module": type(exc).__module__,
        "stack": "".join(frames),
        "retryable": getattr(exc, "retryable", None),
    }


class Span:
    """A single operation. Use ``with run.span(...) as span:``."""

    __slots__ = (
        "_run",
        "_t0",
        "_token",
        "_closed",
        "_redactor",
        "id",
        "name",
        "kind",
        "parent_span_id",
        "started_at",
        "ended_at",
        "duration_ms",
        "status",
        "input",
        "output",
        "error",
        "tool_name",
        "tool_args",
        "tool_response",
        "attempt",
        "retries",
        "side_effect",
        "model",
        "attributes",
        "events",
        "depends_on",
    )

    def __init__(
        self,
        run: "Run",
        name: str,
        *,
        kind: str = "custom",
        parent: "Span | None" = None,
        tool_name: str | None = None,
        tool_args: Any = _MISSING,
        input: Any = _MISSING,
        attempt: int = 1,
        side_effect: bool | None = None,
        attributes: Mapping[str, Any] | None = None,
        depends_on: list[str] | None = None,
    ) -> None:
        if kind not in SPAN_KINDS:
            raise ValueError(f"unknown span kind {kind!r}; expected one of {SPAN_KINDS}")
        self._run = run
        self._redactor = run._debugger._redactor
        self._closed = False
        self._token = None
        self._t0 = time.perf_counter()
        self.id = new_span_id()
        self.name = name
        self.kind = kind
        self.parent_span_id = parent.id if parent is not None else None
        self.started_at = utc_now_iso()
        self.ended_at: str | None = None
        self.duration_ms: float | None = None
        self.status = "ok"
        self.input = input
        self.output = _MISSING
        self.error: dict[str, Any] | None = None
        self.tool_name = tool_name
        self.tool_args = tool_args
        self.tool_response = _MISSING
        self.attempt = attempt
        self.retries = 0
        self.side_effect = bool(side_effect) if side_effect is not None else False
        self.model: dict[str, Any] | None = None
        self.attributes: dict[str, Any] = dict(attributes or {})
        self.events: list[dict[str, Any]] = []
        #: Span ids this operation read data from. Declared by the application,
        #: so the analysis engine can reason about dependencies rather than
        #: guessing causality from timestamps.
        self.depends_on: list[str] = list(depends_on or [])

    # -- context manager ----------------------------------------------------
    def __enter__(self) -> "Span":
        from . import context as ctx

        self._token = ctx.set_span(self)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        from . import context as ctx

        if self._token is not None:
            try:
                ctx.reset_span(self._token)
            except ValueError:  # pragma: no cover - cross-context misuse
                pass
            self._token = None
        try:
            if exc is not None and isinstance(exc, BaseException):
                self.status = "error"
                if self.error is None:
                    self.error = exception_info(exc)
            self._finish()
        except Exception as err:  # instrumentation must not mask the app error
            self._run._instrumentation_failure(f"failed to close span {self.name!r}", err)
        return False  # never suppress application exceptions

    # -- mutation -----
    def set_input(self, value: Any) -> "Span":
        self.input = value
        return self

    def set_output(self, value: Any) -> "Span":
        self.output = value
        return self

    def set_tool_response(self, value: Any) -> "Span":
        self.tool_response = value
        return self

    def record_tool(
        self,
        *,
        tool_name: str | None = None,
        args: Any = _MISSING,
        response: Any = _MISSING,
        side_effect: bool | None = None,
    ) -> "Span":
        if tool_name is not None:
            self.tool_name = tool_name
        if args is not _MISSING:
            self.tool_args = args
        if response is not _MISSING:
            self.tool_response = response
        if side_effect is not None:
            self.side_effect = bool(side_effect)
        return self

    def set_model(self, **fields: Any) -> "Span":
        merged = dict(self.model or {})
        merged.update({k: v for k, v in fields.items() if v is not None})
        self.model = merged
        return self

    def set_attribute(self, key: str, value: Any) -> "Span":
        self.attributes[key] = value
        return self

    def set_attributes(self, values: Mapping[str, Any]) -> "Span":
        self.attributes.update(values)
        return self

    def mark_side_effect(self, value: bool = True) -> "Span":
        self.side_effect = value
        return self

    def retry(self, attempt: int | None = None) -> "Span":
        """Record that this operation is being retried."""
        self.retries += 1
        if attempt is not None:
            self.attempt = attempt
        return self

    def fail(self, exc: BaseException | str) -> "Span":
        self.status = "error"
        self.error = (
            exception_info(exc) if isinstance(exc, BaseException) else {"type": "SpanFailure", "message": exc}
        )
        return self

    def cancel(self) -> "Span":
        self.status = "cancelled"
        return self

    def add_event(self, type: str, payload: Any = None) -> "Span":
        """Attach a point-in-time event to this span and flush it immediately."""
        event = {
            "id": new_event_id(),
            "type": type,
            "timestamp": utc_now_iso(),
            "payload": payload,
        }
        self.events.append(event)
        self._run._emit_event(span_id=self.id, event=event)
        return self

    def child(self, name: str, **kwargs: Any) -> "Span":
        """Create a nested span whose parent is this span."""
        return self._run.span(name, parent=self, **kwargs)

    # -- serialisation 
    def _payload(self) -> dict[str, Any]:
        red = self._redactor
        capture = self._run._debugger.capture_io

        def maybe(value: Any) -> Any:
            if value is _MISSING:
                return None
            return red.redact(value) if capture else _withheld(value)

        return {
            "id": self.id,
            "run_id": self._run.id,
            "parent_span_id": self.parent_span_id,
            "name": self.name,
            "kind": self.kind,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "input": maybe(self.input),
            "output": maybe(self.output),
            "error": red.redact(self.error) if self.error else None,
            "tool_name": self.tool_name,
            "tool_args": maybe(self.tool_args),
            "tool_response": maybe(self.tool_response),
            "attempt": self.attempt,
            "retries": self.retries,
            "side_effect": self.side_effect,
            "model": red.redact(self.model) if self.model else None,
            "attributes": red.redact(self.attributes) if self.attributes else {},
            "depends_on": list(self.depends_on),
        }

    def _finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.ended_at = utc_now_iso()
        self.duration_ms = round((time.perf_counter() - self._t0) * 1000.0, 3)
        self._run._emit_span(self)


def _withheld(value: Any) -> dict[str, Any]:
    from .redact import hash_value

    return hash_value(value)
