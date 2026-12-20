"""Mocked tool provider used by replay and by generated regression tests.

The provider serves *recorded* responses in sequence per tool name. It never
calls the real tool, so replaying a trace cannot repeat a side effect.

Sequence matching (rather than argument matching) is deliberate: it is what
detects divergence. If the agent asks for a different transaction than it did
in the original run, the recorded response for that position belongs to a
different argument set, and the provider reports a divergence instead of
quietly serving something plausible.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, Sequence


class RecordedToolError(Exception):
    """Re-raises a tool error captured in the original trace."""

    def __init__(self, error_type: str, message: str, *, tool: str | None = None) -> None:
        super().__init__(f"{error_type}: {message}")
        self.error_type = error_type
        self.message = message
        self.tool = tool
        self.retryable = True


class ReplayDivergence:
    """One observed difference between the replay and the recording."""

    __slots__ = ("tool", "index", "expected_args", "actual_args", "kind", "detail")

    def __init__(
        self,
        *,
        tool: str,
        index: int,
        kind: str,
        detail: str,
        expected_args: Any = None,
        actual_args: Any = None,
    ) -> None:
        self.tool = tool
        self.index = index
        self.kind = kind
        self.detail = detail
        self.expected_args = expected_args
        self.actual_args = actual_args

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "index": self.index,
            "kind": self.kind,
            "detail": self.detail,
            "expected_args": self.expected_args,
            "actual_args": self.actual_args,
        }

    def __repr__(self) -> str:  # pragma: no cover
        return f"ReplayDivergence({self.tool}#{self.index} {self.kind}: {self.detail})"


class ReplayInputUnavailable(Exception):
    """The trace does not contain a response for this tool call."""

    def __init__(self, tool: str, args: Any) -> None:
        super().__init__(f"no recorded response for tool {tool!r} with args {args!r}")
        self.tool = tool
        self.args = args


class MockedTools:
    """Serves recorded tool responses. Drop-in replacement for real tools.

    ``recorded`` is a sequence of calls, each::

        {"tool": "lookup_transaction",
         "args": {"transaction_id": "103"},
         "response": {...},          # present when the call succeeded
         "error": {"type": "ToolTimeout", "message": "..."}}  # when it raised
    """

    def __init__(
        self,
        recorded: Sequence[Mapping[str, Any]],
        *,
        on_divergence: Callable[[ReplayDivergence], None] | None = None,
        compare_args: bool = True,
    ) -> None:
        self._queues: dict[str, list[dict[str, Any]]] = {}
        for index, call in enumerate(recorded):
            entry = dict(call)
            entry.setdefault("index", index)
            self._queues.setdefault(str(entry.get("tool")), []).append(entry)
        self._cursors: dict[str, int] = {}
        self._compare_args = compare_args
        self._on_divergence = on_divergence
        self.divergences: list[ReplayDivergence] = []
        self.unavailable: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []

    # -- API ---
    def call(self, tool: str, args: Mapping[str, Any] | None = None) -> Any:
        """Serve the next recorded response for ``tool``."""
        args = dict(args or {})
        queue = self._queues.get(tool, [])
        cursor = self._cursors.get(tool, 0)
        self.calls.append({"tool": tool, "args": args})

        if cursor >= len(queue):
            self.unavailable.append({"tool": tool, "args": args})
            raise ReplayInputUnavailable(tool, args)

        entry = queue[cursor]
        self._cursors[tool] = cursor + 1

        if self._compare_args:
            expected = entry.get("args") or {}
            if _normalise(expected) != _normalise(args):
                self._divergence(
                    ReplayDivergence(
                        tool=tool,
                        index=cursor,
                        kind="tool_arguments",
                        detail=(
                            f"replay called {tool} with different arguments than the recorded run "
                            f"(recorded {expected!r}, replayed {args!r})"
                        ),
                        expected_args=expected,
                        actual_args=args,
                    )
                )

        error = entry.get("error")
        if error:
            raise RecordedToolError(
                str(error.get("type", "ToolError")),
                str(error.get("message", "")),
                tool=tool,
            )
        return entry.get("response")

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith("_"):
            raise AttributeError(name)

        def caller(*args: Any, **kwargs: Any) -> Any:
            call_args: dict[str, Any]
            if kwargs and not args:
                call_args = dict(kwargs)
            elif len(args) == 1 and not kwargs and isinstance(args[0], Mapping):
                call_args = dict(args[0])
            else:
                call_args = {"args": list(args), "kwargs": kwargs}
            return self.call(name, call_args)

        return caller

    # -- introspection -----------------------------------------------------
    @property
    def remaining(self) -> dict[str, int]:
        return {
            tool: len(queue) - self._cursors.get(tool, 0) for tool, queue in self._queues.items()
        }

    @property
    def exhausted(self) -> bool:
        return all(v <= 0 for v in self.remaining.values())

    def _divergence(self, divergence: ReplayDivergence) -> None:
        self.divergences.append(divergence)
        if self._on_divergence is not None:
            self._on_divergence(divergence)


def _normalise(value: Any) -> Any:
    """Compare arguments without being fooled by int/str ids or key order."""
    if isinstance(value, Mapping):
        return {str(k): _normalise(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalise(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return value


def recorded_calls_from_mocks(mocks: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Normalise mock definitions for embedding in generated tests."""
    return [dict(m) for m in mocks]
