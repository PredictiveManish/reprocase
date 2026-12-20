"""Run: one end-to-end agent execution."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Mapping

from . import context as ctx
from .ids import new_artifact_id, new_event_id, new_run_id
from .span import Span, exception_info, utc_now_iso

if TYPE_CHECKING:  # pragma: no cover
    from .debugger import Debugger


class Run:
    """A single agent execution. Use ``with debugger.run(task=...) as run:``."""

    def __init__(
        self,
        debugger: "Debugger",
        task: str,
        *,
        run_id: str | None = None,
        input: Any = None,
        metadata: Mapping[str, Any] | None = None,
        contract: Any = None,
        mode: str = "record",
        replay_of: str | None = None,
    ) -> None:
        self._debugger = debugger
        self._t0 = time.perf_counter()
        self._seq = 0
        self._token = None
        self._closed = False
        self._open_spans: list[Span] = []
        self.id = run_id or new_run_id()
        self.task = task
        self.input = input
        self.metadata = dict(metadata or {})
        self.contract = contract
        self.mode = mode
        self.replay_of = replay_of
        self.started_at = utc_now_iso()
        self.ended_at: str | None = None
        self.duration_ms: float | None = None
        self.status = "ok"
        self.output: Any = None
        self.error: dict[str, Any] | None = None
        self.evaluations: list[dict[str, Any]] = []
        self.artifacts: list[dict[str, Any]] = []

    # -- context manager ----------------------------------------------------
    def __enter__(self) -> "Run":
        self._debugger.last_run_id = self.id
        self._token = ctx.set_run(self)
        self._emit(
            "run_start",
            {
                "id": self.id,
                "task": self.task,
                "input": self._redact(self.input),
                "metadata": self._redact(self.metadata),
                "contract": self._redact(self.contract),
                "mode": self.mode,
                "replay_of": self.replay_of,
                "started_at": self.started_at,
                "agent_version": self._debugger.agent_version,
                "app_version": self._debugger.app_version,
                "sdk_version": self._debugger.version,
            },
        )
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._token is not None:
            try:
                ctx.reset_run(self._token)
            except ValueError:  # pragma: no cover
                pass
            self._token = None
        try:
            if exc is not None and isinstance(exc, BaseException):
                self.status = "error"
                if self.error is None:
                    self.error = exception_info(exc)
            for span in list(self._open_spans):
                span.status = "incomplete"
                try:
                    span._finish()
                except Exception as err:
                    self._instrumentation_failure("failed to close open span", err)
            self._open_spans.clear()
            self._close()
        except Exception as err:
            self._instrumentation_failure("failed to close run", err)
        return False

    # -- operations ---
    def span(
        self,
        name: str,
        *,
        kind: str = "custom",
        parent: Span | None = None,
        tool_name: str | None = None,
        tool_args: Any = None,
        input: Any = None,
        attempt: int = 1,
        side_effect: bool | None = None,
        attributes: Mapping[str, Any] | None = None,
        depends_on: list[str] | None = None,
    ) -> Span:
        """Open a span. Parent defaults to the currently active span."""
        if parent is None:
            parent = ctx.current_span()
        span = Span(
            self,
            name,
            kind=kind,
            parent=parent,
            tool_name=tool_name,
            tool_args=tool_args if tool_args is not None else _no_value(),
            input=input if input is not None else _no_value(),
            attempt=attempt,
            side_effect=side_effect,
            attributes=attributes,
            depends_on=depends_on,
        )
        self._open_spans.append(span)
        return span

    def tool_call(
        self,
        name: str,
        args: Mapping[str, Any],
        fn: Callable[[], Any],
        *,
        side_effect: bool | None = None,
        attempt: int = 1,
        parent: Span | None = None,
        depends_on: list[str] | None = None,
    ) -> Any:
        """Execute ``fn`` as a tool call with the tool metadata recorded.

        Exceptions are recorded on the span and re-raised unchanged.
        """
        with self.span(
            name,
            kind="tool",
            tool_name=name,
            tool_args=dict(args),
            attempt=attempt,
            side_effect=side_effect,
            parent=parent,
            depends_on=depends_on,
        ) as span:
            result = fn()
            span.set_tool_response(result)
            span.set_output(result)
            return result

    def event(self, type: str, payload: Any = None) -> None:
        self._emit_event(span_id=ctx.current_span().id if ctx.current_span() else None, event={
            "id": new_event_id(),
            "type": type,
            "timestamp": utc_now_iso(),
            "payload": payload,
        })

    def evaluate(
        self,
        name: str,
        *,
        passed: bool,
        score: float | None = None,
        details: Any = None,
        span: Span | None = None,
    ) -> None:
        """Record a developer assertion or an external evaluation result."""
        record = {
            "id": new_event_id(),
            "run_id": self.id,
            "span_id": (span or ctx.current_span()).id if (span or ctx.current_span()) else None,
            "name": name,
            "passed": bool(passed),
            "score": score,
            "details": self._redact(details),
            "timestamp": utc_now_iso(),
        }
        self.evaluations.append(record)
        self._emit("evaluation", record)

    def assert_that(self, name: str, condition: Any, details: Any = None) -> bool:
        """Record an expectation. Does not raise: the engine reports it."""
        passed = bool(condition)
        self.evaluate(name, passed=passed, details=details)
        return passed

    def set_output(self, value: Any) -> None:
        self.output = value

    def fail(self, exc: BaseException | str) -> None:
        self.status = "error"
        self.error = (
            exception_info(exc) if isinstance(exc, BaseException) else {"type": "RunFailure", "message": exc}
        )

    def add_artifact(self, kind: str, data: bytes | str, name: str | None = None) -> str:
        """Store a binary or text artifact next to the trace file."""
        artifact_id = new_artifact_id()
        payload = data.encode() if isinstance(data, str) else data
        record = {
            "id": artifact_id,
            "run_id": self.id,
            "kind": kind,
            "name": name or f"{artifact_id}.bin",
            "size": len(payload),
        }
        path = self._debugger._sink_write_artifact(self.id, record["name"], payload)
        if path is not None:
            record["path"] = str(path)
        self.artifacts.append(record)
        self._emit("artifact", record)
        return artifact_id

    # -- internals ----
    def _redact(self, value: Any) -> Any:
        if not self._debugger.capture_io:
            from .redact import hash_value

            return hash_value(value)
        return self._debugger._redactor.redact(value)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _emit(self, type: str, data: dict[str, Any]) -> None:
        record = {
            "schema_version": self._debugger.schema_version,
            "type": type,
            "run_id": self.id,
            "project": self._debugger.project,
            "seq": self._next_seq(),
            "ts": utc_now_iso(),
            "data": data,
        }
        try:
            self._debugger._sink.write(record)
        except Exception as err:
            self._instrumentation_failure(f"failed to write {type} record", err)

    def _emit_event(self, span_id: str | None, event: dict[str, Any]) -> None:
        self._emit(
            "event",
            {
                "id": event["id"],
                "span_id": span_id,
                "type": event["type"],
                "timestamp": event["timestamp"],
                "payload": self._redact(event["payload"]),
            },
        )

    def _emit_span(self, span: Span) -> None:
        self._emit("span", span._payload())
        if span in self._open_spans:
            self._open_spans.remove(span)

    def _instrumentation_failure(self, message: str, exc: BaseException | None = None) -> None:
        self._debugger._handle_instrumentation_failure(message, exc, run=self)

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.ended_at = utc_now_iso()
        self.duration_ms = round((time.perf_counter() - self._t0) * 1000.0, 3)
        self._emit(
            "run_end",
            {
                "id": self.id,
                "status": self.status,
                "ended_at": self.ended_at,
                "duration_ms": self.duration_ms,
                "output": self._redact(self.output),
                "error": self._redact(self.error) if self.error else None,
                "evaluation_count": len(self.evaluations),
            },
        )
        self._debugger._release_run(self)


class _NoValue:
    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover
        return "<unset>"


_NO_VALUE = _NoValue()


def _no_value() -> Any:
    """Sentinel meaning "argument not supplied" (distinct from ``None``)."""
    from .span import _MISSING

    return _MISSING


__all__ = ["Run"]
