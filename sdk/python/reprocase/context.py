"""Context propagation for nested runs and spans.

``contextvars`` gives correct nesting for synchronous code and for asyncio
tasks. It does **not** cross thread boundaries; a span started in another
thread must be given its parent explicitly with ``parent=``. That limitation is
documented rather than hidden, because guessing a parent would corrupt the
causal graph.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from .run import Run
    from .span import Span

_current_run: ContextVar[Any] = ContextVar("reprocase_current_run", default=None)
_current_span: ContextVar[Any] = ContextVar("reprocase_current_span", default=None)


def current_run() -> "Run | None":
    return _current_run.get()


def current_span() -> "Span | None":
    return _current_span.get()


def set_run(run: "Run | None") -> Token:
    return _current_run.set(run)


def reset_run(token: Token) -> None:
    _current_run.reset(token)


def set_span(span: "Span | None") -> Token:
    return _current_span.set(span)


def reset_span(token: Token) -> None:
    _current_span.reset(token)
