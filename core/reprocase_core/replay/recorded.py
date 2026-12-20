"""Extract a replayable record from a captured run."""

from __future__ import annotations

from typing import Any

from ..models import ExecutionGraph, Run, RunContract, Span, ToolContract


def recorded_tool_calls(graph: ExecutionGraph) -> list[dict[str, Any]]:
    """Tool calls in timeline order, in the shape :class:`MockedTools` serves."""
    calls: list[dict[str, Any]] = []
    for span in graph.tool_spans():
        entry: dict[str, Any] = {
            "tool": span.operation,
            "args": span.tool_args if isinstance(span.tool_args, dict) else {},
            "span_id": span.id,
            "side_effect": span.side_effect,
        }
        if span.error is not None:
            entry["error"] = {"type": span.error.type, "message": span.error.message}
        else:
            entry["response"] = span.tool_response
        calls.append(entry)
    return calls


def side_effecting_operations(run: Run, graph: ExecutionGraph, contract: RunContract | None) -> set[str]:
    """Operations that may change the outside world, from the contract and the trace."""
    names: set[str] = set()
    if contract is not None:
        names.update(t.name for t in contract.tools if t.side_effects)
    names.update(s.operation for s in graph.tool_spans() if s.side_effect)
    return names


def tool_contracts(contract: RunContract | None) -> dict[str, ToolContract]:
    return contract.tool_contracts() if contract else {}


def replay_arguments(run: Run) -> dict[str, Any]:
    """Extra keyword arguments the recorded run was executed with.

    ``run.input`` carries what the application was called with, so a replay can
    reconstruct the same call instead of guessing it.
    """
    payload = run.input if isinstance(run.input, dict) else {}
    return {k: v for k, v in payload.items() if k != "task"}


__all__ = [
    "recorded_tool_calls",
    "replay_arguments",
    "side_effecting_operations",
    "tool_contracts",
]
