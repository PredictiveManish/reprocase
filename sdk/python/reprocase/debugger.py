"""The ``Debugger`` entry point."""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, TypeVar

from .errors import ConfigurationError, InstrumentationError
from .redact import Redactor
from .run import Run
from .sink import JsonlSink, NullSink, Sink, report_instrumentation_error

__version__ = "0.2.0"
SCHEMA_VERSION = 1

F = TypeVar("F", bound=Callable[..., Any])


class Debugger:
    """Records agent executions to a local, append-only trace store.

    Parameters
    ----------
    project:
        Logical application name. Traces are grouped by it.
    storage:
        Directory for trace files. Created if missing.
    strict:
        When ``True``, an internal instrumentation failure raises
        :class:`InstrumentationError` instead of being reported and swallowed.
        Default ``False``: instrumentation never crashes the monitored app.
    capture_io:
        When ``False``, span inputs/outputs are stored as salted digests with
        lengths instead of content. Metadata, tool names and timings are still
        recorded.
    """

    version = __version__
    schema_version = SCHEMA_VERSION

    def __init__(
        self,
        project: str,
        storage: str | Path = "./agent_runs",
        *,
        strict: bool = False,
        capture_io: bool = True,
        redact: bool = True,
        sensitive_keys: Iterable[str] = (),
        value_patterns: Iterable[tuple[str, str]] | None = None,
        max_str_len: int = 4096,
        agent_version: str | None = None,
        app_version: str | None = None,
        enabled: bool = True,
        sink: Sink | None = None,
        fsync: bool = False,
        default_mode: str = "record",
        default_replay_of: str | None = None,
    ) -> None:
        if not project or not isinstance(project, str):
            raise ConfigurationError("project must be a non-empty string")
        self.project = project
        self.storage = Path(storage)
        self.strict = strict
        self.capture_io = capture_io
        self.agent_version = agent_version
        self.app_version = app_version
        self.enabled = enabled
        #: Applied to every run this debugger opens unless the caller overrides it.
        #: A replay harness sets these so the runs it produces are labelled as
        #: replays without the application having to know.
        self.default_mode = default_mode
        self.default_replay_of = default_replay_of
        #: Id of the most recently opened run. Lets a test harness find the run
        #: that the application opened for itself, instead of wrapping it in a
        #: second, empty run.
        self.last_run_id: str | None = None
        self._redactor = Redactor(
            enabled=redact,
            sensitive_keys=sensitive_keys,
            value_patterns=value_patterns,
            max_str_len=max_str_len,
        )
        if sink is not None:
            self._sink: Sink = sink
        elif enabled:
            self._sink = JsonlSink(self.storage, fsync=fsync)
        else:
            self._sink = NullSink()

    # -- runs ---
    def run(
        self,
        task: str,
        *,
        input: Any = None,
        metadata: Mapping[str, Any] | None = None,
        contract: Any = None,
        run_id: str | None = None,
        mode: str | None = None,
        replay_of: str | None = None,
    ) -> Run:
        """Start a run. Use as a context manager."""
        return Run(
            self,
            task,
            run_id=run_id,
            input=input,
            metadata=metadata,
            contract=contract,
            mode=mode or self.default_mode,
            replay_of=replay_of if replay_of is not None else self.default_replay_of,
        )

    # -- decorators ---
    def instrument(self, name: str | None = None, *, kind: str = "custom") -> Callable[[F], F]:
        """Decorate a function so each call becomes a child span."""

        def decorator(fn: F) -> F:
            span_name = name or fn.__name__

            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                from . import context as ctx

                run = ctx.current_run()
                if run is None:
                    return fn(*args, **kwargs)
                with run.span(span_name, kind=kind) as span:
                    try:
                        result = fn(*args, **kwargs)
                    except Exception as exc:
                        span.fail(exc)
                        raise
                    span.set_output(result)
                    return result

            return wrapper  # type: ignore[return-value]

        return decorator

    def tool(
        self,
        name: str | None = None,
        *,
        side_effect: bool | None = None,
    ) -> Callable[[F], F]:
        """Decorate a tool function; arguments and response are recorded."""

        def decorator(fn: F) -> F:
            tool_name = name or fn.__name__

            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                from . import context as ctx

                run = ctx.current_run()
                if run is None:
                    return fn(*args, **kwargs)
                call_args = _bind_arguments(fn, args, kwargs)
                with run.span(
                    tool_name,
                    kind="tool",
                    tool_name=tool_name,
                    tool_args=call_args,
                    side_effect=side_effect,
                ) as span:
                    try:
                        result = fn(*args, **kwargs)
                    except Exception as exc:
                        span.fail(exc)
                        raise
                    span.set_tool_response(result)
                    span.set_output(result)
                    return result

            return wrapper  # type: ignore[return-value]

        return decorator

    # -- lifecycle ----
    def close(self) -> None:
        try:
            self._sink.close()
        except Exception as err:  # pragma: no cover - defensive
            self._handle_instrumentation_failure("failed to close sink", err)

    def __enter__(self) -> "Debugger":
        return self

    def __exit__(self, *exc_info: Any) -> bool:
        self.close()
        return False

    # -- internals ----
    def _handle_instrumentation_failure(
        self, message: str, exc: BaseException | None = None, *, run: Run | None = None
    ) -> None:
        if self.strict:
            raise InstrumentationError(f"{message}: {exc}") from exc
        report_instrumentation_error(message, exc)
        if run is not None:
            try:
                run._emit(
                    "instrumentation_error",
                    {"message": message, "error": str(exc) if exc else None},
                )
            except Exception:  # pragma: no cover - the sink itself is broken
                pass

    def _release_run(self, run: Run) -> None:
        return None

    def _sink_write_artifact(self, run_id: str, name: str, payload: bytes) -> Path | None:
        if not isinstance(self._sink, JsonlSink):
            return None
        path = self._sink.path_for(self.project, run_id).parent / "artifacts" / run_id / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path


def _bind_arguments(fn: Callable[..., Any], args: tuple, kwargs: dict) -> dict[str, Any]:
    """Map positional and keyword arguments onto parameter names."""
    import inspect

    try:
        signature = inspect.signature(fn)
        bound = signature.bind_partial(*args, **kwargs)
        return dict(bound.arguments)
    except (TypeError, ValueError):  # pragma: no cover - exotic callables
        return {"args": list(args), "kwargs": kwargs}
