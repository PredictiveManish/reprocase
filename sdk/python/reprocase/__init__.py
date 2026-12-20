"""reprocase — framework-independent instrumentation for AI agent runs.

Quick start::

    from reprocase import Debugger

    debugger = Debugger(project="customer-support-agent", storage="./agent_runs")

    with debugger.run(task="Process refund for transaction 103") as run:
        with run.span("transaction_lookup", kind="tool") as span:
            result = lookup_transaction("103")
            span.set_output(result)

The SDK writes append-only JSONL trace files. It has no dependency on the
analysis engine, a database or a network service.
"""

from __future__ import annotations

from .debugger import Debugger, __version__
from .errors import (
    AgentDebuggerError,
    ConfigurationError,
    InstrumentationError,
    ReplayApprovalRequired,
    ReplayInputUnavailable,
)
from .mock import MockedTools, RecordedToolError, ReplayDivergence
from .run import Run
from .span import Span

__all__ = [
    "Debugger",
    "Run",
    "Span",
    "MockedTools",
    "RecordedToolError",
    "ReplayDivergence",
    "AgentDebuggerError",
    "ConfigurationError",
    "InstrumentationError",
    "ReplayInputUnavailable",
    "ReplayApprovalRequired",
    "__version__",
]
