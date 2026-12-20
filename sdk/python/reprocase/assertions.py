"""Assertion helpers for generated regression tests.

Generated tests import only this module and the agent entrypoint, so they stay
self-contained: no network, no database, no recorded-file path to keep in sync.
The mocks are embedded as a literal in the generated test file.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .debugger import Debugger
from .mock import MockedTools


@dataclass
class RunView:
    """A read-only view over a completed run, backed by its trace records."""

    run_id: str
    status: str
    output: Any = None
    error: Any = None
    records: list[dict[str, Any]] = field(default_factory=list)
    replay_divergences: list[dict[str, Any]] = field(default_factory=list)
    replay_unavailable: list[dict[str, Any]] = field(default_factory=list)

    # -- derived views 
    @property
    def spans(self) -> list[dict[str, Any]]:
        return [r["data"] for r in self.records if r.get("type") == "span"]

    @property
    def evaluations(self) -> list[dict[str, Any]]:
        return [r["data"] for r in self.records if r.get("type") == "evaluation"]

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        return [s for s in self.spans if s.get("kind") == "tool"]

    def span(self, name: str) -> dict[str, Any] | None:
        for span in self.spans:
            if span.get("name") == name:
                return span
        return None

    def spans_named(self, name: str) -> list[dict[str, Any]]:
        return [s for s in self.spans if s.get("name") == name]

    def tool_sequence(self) -> list[str]:
        return [str(s.get("tool_name") or s.get("name")) for s in self.tool_calls]

    def describe(self) -> str:
        lines = [f"run {self.run_id} status={self.status}"]
        for span in self.spans:
            args = span.get("tool_args")
            err = span.get("error")
            lines.append(
                f"  - {span.get('name')} kind={span.get('kind')} status={span.get('status')}"
                + (f" args={json.dumps(args, default=str)}" if args is not None else "")
                + (f" error={err.get('type')}: {err.get('message')}" if err else "")
            )
        return "\n".join(lines)


def run_with_mocks(
    agent: Callable[..., Any],
    task: str,
    mocks: Sequence[Mapping[str, Any]],
    *,
    agent_kwargs: Mapping[str, Any] | None = None,
    project: str = "regression",
    storage: str | Path | None = None,
    capture_io: bool = True,
) -> RunView:
    """Run ``agent`` against recorded mocks and return the resulting view.

    ``agent`` must accept ``task=``, ``debugger=`` and ``tools=`` keyword
    arguments. That three-argument seam is the integration contract for replay
    and regression testing; see ``docs/architecture.md``.
    """
    tools = MockedTools(mocks)
    view = _execute(
        agent,
        task,
        tools=tools,
        agent_kwargs=agent_kwargs,
        project=project,
        storage=storage,
        capture_io=capture_io,
        metadata={"mode": "regression_test", "generated": True, "tools": "mocked"},
    )
    view.replay_divergences = [d.to_dict() for d in tools.divergences]
    view.replay_unavailable = list(tools.unavailable)
    return view


def run_scenario(
    agent: Callable[..., Any],
    task: str,
    *,
    scenario: str = "none",
    tools_factory: Callable[[str], Any] | None = None,
    agent_kwargs: Mapping[str, Any] | None = None,
    project: str = "regression",
    storage: str | Path | None = None,
    capture_io: bool = True,
) -> RunView:
    """Run ``agent`` for a named scenario using the application's own fixtures.

    Use this when the application can reproduce the conditions deterministically
    offline (a fixture database, a fault injector). It is preferable to mocks
    when the fix changes which tool calls happen, because a recording can only
    serve the calls that were recorded.
    """
    tools = tools_factory(scenario) if tools_factory is not None else None
    extra = {"scenario": scenario}
    if agent_kwargs:
        extra.update(agent_kwargs)
    return _execute(
        agent,
        task,
        tools=tools,
        agent_kwargs=extra,
        project=project,
        storage=storage,
        capture_io=capture_io,
        metadata={"mode": "regression_test", "generated": True, "scenario": scenario},
    )


def _execute(
    agent: Callable[..., Any],
    task: str,
    *,
    tools: Any,
    agent_kwargs: Mapping[str, Any] | None,
    project: str,
    storage: str | Path | None,
    capture_io: bool,
    metadata: Mapping[str, Any],
) -> RunView:
    tmpdir: tempfile.TemporaryDirectory[str] | None = None
    if storage is None:
        tmpdir = tempfile.TemporaryDirectory(prefix="reprocase_regression_")
        storage = tmpdir.name

    debugger = Debugger(project=project, storage=storage, capture_io=capture_io)
    status = "ok"
    output: Any = None
    error: Any = None
    # The application opens its own run; wrapping it in a second one would
    # produce an empty outer trace and an inner trace nobody looks at.
    try:
        output = agent(task=task, debugger=debugger, tools=tools, **dict(agent_kwargs or {}))
    except Exception as exc:  # the failure is the observation, not an error
        status = "error"
        error = {"type": type(exc).__name__, "message": str(exc)}
    finally:
        debugger.close()

    run_id = debugger.last_run_id or ""
    if not run_id:
        raise RuntimeError(
            "the agent did not open an reprocase run; it must use the debugger it is given"
        )

    records = _read_records(Path(storage), project, run_id)
    view = RunView(
        run_id=run_id,
        status=status,
        output=output,
        error=error,
        records=records,
    )
    if tmpdir is not None:
        view.records = records  # keep records in memory before the temp dir goes away
        tmpdir.cleanup()
    return view


def _read_records(storage: Path, project: str, run_id: str) -> list[dict[str, Any]]:
    path = storage / _safe(project) / f"{run_id}.jsonl"
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:  # pragma: no cover - truncated trace
            continue
    return records


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)


class _Expect:
    """Assertions used by generated tests. Each raises AssertionError with evidence."""

    @staticmethod
    def _fail(view: RunView, message: str) -> None:
        raise AssertionError(f"{message}\n\nObserved run:\n{view.describe()}")

    def status_ok(self, view: RunView) -> None:
        if view.status != "ok":
            self._fail(view, f"expected run status 'ok', got {view.status!r}")

    def status_is(self, view: RunView, expected: str) -> None:
        if view.status != expected:
            self._fail(view, f"expected run status {expected!r}, got {view.status!r}")

    def span_exists(self, view: RunView, name: str) -> None:
        if view.span(name) is None:
            self._fail(view, f"expected a {name!r} span; spans were {[s.get('name') for s in view.spans]}")

    def tool_was_called(self, view: RunView, tool: str) -> bool:
        """Non-raising predicate, used for conditional assertions."""
        return tool in view.tool_sequence()

    def tool_called(self, view: RunView, tool: str) -> None:
        if tool not in view.tool_sequence():
            self._fail(view, f"expected tool {tool!r} to be called; calls were {view.tool_sequence()}")

    def tool_not_called(self, view: RunView, tool: str) -> None:
        if tool in view.tool_sequence():
            self._fail(view, f"expected tool {tool!r} NOT to be called; calls were {view.tool_sequence()}")

    def tool_call_count(self, view: RunView, tool: str, count: int) -> None:
        actual = view.tool_sequence().count(tool)
        if actual != count:
            self._fail(view, f"expected {tool!r} to be called {count} time(s), got {actual}")

    def tool_arg_equals(self, view: RunView, tool: str, arg: str, expected: Any) -> None:
        calls = view.spans_named(tool)
        if not calls:
            self._fail(view, f"tool {tool!r} was never called; calls were {view.tool_sequence()}")
        actual_values = [((c.get("tool_args") or {}).get(arg)) for c in calls]
        if expected not in [_loose(v) for v in actual_values]:
            self._fail(
                view,
                f"expected {tool}.{arg} == {expected!r}; observed {actual_values!r}",
            )

    def tool_before(self, view: RunView, first: str, second: str) -> None:
        seq = view.tool_sequence()
        if first not in seq or second not in seq:
            self._fail(view, f"expected both {first!r} and {second!r} to be called; calls were {seq}")
        if seq.index(first) > seq.index(second):
            self._fail(view, f"expected {first!r} before {second!r}; calls were {seq}")

    def output_contains(self, view: RunView, text: str) -> None:
        blob = json.dumps(view.output, default=str)
        if text.lower() not in blob.lower():
            self._fail(view, f"expected run output to contain {text!r}; output was {blob[:600]}")

    def output_matches(self, view: RunView, pattern: str) -> None:
        import re

        blob = json.dumps(view.output, default=str)
        if not re.search(pattern, blob):
            self._fail(view, f"expected run output to match {pattern!r}; output was {blob[:600]}")

    def no_replay_divergence(self, view: RunView) -> None:
        if view.replay_divergences:
            self._fail(view, f"replay diverged from the recording: {view.replay_divergences}")

    def all_recorded_inputs_available(self, view: RunView) -> None:
        if view.replay_unavailable:
            self._fail(view, f"replay needed inputs the trace does not contain: {view.replay_unavailable}")


def _loose(value: Any) -> Any:
    """Treat ``103`` and ``"103"`` as the same transaction id."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return value


expect = _Expect()

__all__ = ["RunView", "expect", "run_scenario", "run_with_mocks"]
