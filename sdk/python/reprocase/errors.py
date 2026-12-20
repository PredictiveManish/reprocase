"""Exceptions raised by the instrumentation SDK.

Design rule: instrumentation must never take down the process it observes.
Instrumentation failures are captured and reported through the sink unless the
developer explicitly opts into ``strict=True``.
"""

from __future__ import annotations


class AgentDebuggerError(Exception):
    """Base class for all SDK errors."""


class InstrumentationError(AgentDebuggerError):
    """Raised for internal SDK failures when ``strict=True``.

    In non-strict mode (the default) the same condition is reported as an
    ``instrumentation_error`` event on the active run and logged to stderr.
    """


class ConfigurationError(AgentDebuggerError):
    """Raised for invalid ``Debugger`` configuration (developer error)."""


class ReplayInputUnavailable(AgentDebuggerError):
    """A replay needed a recorded tool response that the trace does not contain.

    Raised from the mocked tool provider so that a replay can never silently
    invent a response and then be reported as a successful reproduction.
    """


class ReplayApprovalRequired(AgentDebuggerError):
    """A replay would execute a real, side-effecting operation without approval."""
