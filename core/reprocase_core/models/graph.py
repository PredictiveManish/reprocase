"""Reconstructed execution graph.

Two orderings are kept deliberately separate:

* ``seq`` / ``observations`` — the order events were *observed*. This is what
  the recorder saw and is the only thing timing can speak to.
* ``parent_span_id`` — the *causal* structure the application declared.

Conflating them is how trace viewers end up claiming that a slow operation
caused a later error. Here they are separate fields and the diagnosis engine
may only use parentage to claim ancestry.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterator

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from .entities import Evaluation, Run, Span, SpanEvent


class SpanNode(BaseModel):
    model_config = ConfigDict(extra="allow")

    span: Span
    depth: int = 0
    orphan: bool = False
    children: list["SpanNode"] = Field(default_factory=list)

    def walk(self) -> Iterator["SpanNode"]:
        yield self
        for child in self.children:
            yield from child.walk()

    def to_dict(self) -> dict[str, Any]:
        return {
            "span": self.span.model_dump(mode="json"),
            "depth": self.depth,
            "orphan": self.orphan,
            "children": [c.to_dict() for c in self.children],
        }


class Observation(BaseModel):
    """One entry in the reconstructed timeline."""

    model_config = ConfigDict(extra="allow")

    seq: int
    kind: str
    span_id: str | None = None
    label: str = ""
    timestamp: datetime | None = None
    detail: Any = None


class ExecutionGraph(BaseModel):
    model_config = ConfigDict(extra="allow")

    run_id: str
    roots: list[SpanNode] = Field(default_factory=list)
    flat: list[Span] = Field(default_factory=list)
    order: list[str] = Field(default_factory=list)
    parents: dict[str, str | None] = Field(default_factory=dict)
    observations: list[Observation] = Field(default_factory=list)
    orphans: list[str] = Field(default_factory=list)
    #: ``span_id -> [span ids it declared a data dependency on]``
    dependencies: dict[str, list[str]] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    events: list[SpanEvent] = Field(default_factory=list)
    evaluations: list[Evaluation] = Field(default_factory=list)

    _by_id: dict[str, Span] = PrivateAttr(default_factory=dict)
    _children: dict[str, list[str]] = PrivateAttr(default_factory=dict)

    def model_post_init(self, __context: Any) -> None:
        self._reindex()

    def _reindex(self) -> None:
        self._by_id = {s.id: s for s in self.flat}
        children: dict[str, list[str]] = {}
        for span in self.flat:
            if span.parent_span_id:
                children.setdefault(span.parent_span_id, []).append(span.id)
        self._children = children
        deps: dict[str, list[str]] = {}
        for span in self.flat:
            declared = [d for d in (span.depends_on or []) if d in self._by_id]
            if declared:
                deps[span.id] = declared
        self.dependencies = deps

    # -- lookups -----
    def span(self, span_id: str | None) -> Span | None:
        if span_id is None:
            return None
        return self._by_id.get(span_id)

    def find(self, name: str) -> Span | None:
        for span_id in self.order:
            span = self._by_id.get(span_id)
            if span is not None and (span.name == name or span.tool_name == name):
                return span
        return None

    def find_all(self, name: str) -> list[Span]:
        return [
            self._by_id[i]
            for i in self.order
            if i in self._by_id and (self._by_id[i].name == name or self._by_id[i].tool_name == name)
        ]

    def children_of(self, span_id: str) -> list[Span]:
        return [self._by_id[i] for i in self._children.get(span_id, []) if i in self._by_id]

    def descendants(self, span_id: str) -> list[str]:
        out: list[str] = []
        stack = list(self._children.get(span_id, []))
        while stack:
            current = stack.pop()
            if current in out:
                continue
            out.append(current)
            stack.extend(self._children.get(current, []))
        return out

    def ancestors(self, span_id: str) -> list[str]:
        out: list[str] = []
        current = self.parents.get(span_id)
        seen = set()
        while current and current not in seen:
            seen.add(current)
            out.append(current)
            current = self.parents.get(current)
        return out

    def is_ancestor(self, candidate: str, of: str) -> bool:
        return candidate in self.ancestors(of)

    def depth_of(self, span_id: str) -> int:
        return len(self.ancestors(span_id))

    # -- declared dependencies ---------------------------------------------
    def upstream_of(self, span_id: str) -> dict[str, str]:
        """Everything ``span_id`` reads from: ``{span_id: "parentage"|"dependency"}``.

        Transitive. Parentage and declared data dependencies are followed
        together, because an operation's parent may itself depend on data.
        """
        found: dict[str, str] = {}
        queue: list[tuple[str, str]] = []
        for parent in self.ancestors(span_id):
            queue.append((parent, "parentage"))
        for dep in self.dependencies.get(span_id, []):
            queue.append((dep, "dependency"))
        while queue:
            current, why = queue.pop(0)
            if current in found or current == span_id:
                continue
            found[current] = why
            for parent in self.ancestors(current):
                queue.append((parent, "parentage"))
            for dep in self.dependencies.get(current, []):
                queue.append((dep, "dependency"))
        return found

    def causal_relation(self, candidate: str, of: str) -> str | None:
        """``"same"``, ``"parentage"``, ``"dependency"`` or ``None``.

        Returning ``None`` means the trace declares no relationship, and the
        analysis may not claim one.
        """
        if candidate == of:
            return "same"
        return self.upstream_of(of).get(candidate)

    # -- trajectory views --------------------------------------------------
    def tool_spans(self) -> list[Span]:
        return [s for s in self.walk() if s.is_tool]

    def tool_sequence(self) -> list[str]:
        return [s.operation for s in self.tool_spans()]

    def walk(self) -> list[Span]:
        return [self._by_id[i] for i in self.order if i in self._by_id]

    def failed_spans(self) -> list[Span]:
        return [s for s in self.walk() if s.failed]

    def evaluations_for(self, span_id: str) -> list[Evaluation]:
        return [e for e in self.evaluations if e.span_id == span_id]

    def events_for(self, span_id: str) -> list[SpanEvent]:
        return [e for e in self.events if e.span_id == span_id]

    def index_of(self, span_id: str) -> int:
        try:
            return self.order.index(span_id)
        except ValueError:
            return -1

    def to_tree(self) -> list[dict[str, Any]]:
        return [node.to_dict() for node in self.roots]

    def summary(self) -> dict[str, Any]:
        return {
            "span_count": len(self.flat),
            "root_count": len(self.roots),
            "depth": max((self.depth_of(s.id) for s in self.flat), default=0),
            "tool_calls": self.tool_sequence(),
            "failed_spans": [s.id for s in self.failed_spans()],
            "orphans": self.orphans,
        }


class ExecutionBundle(BaseModel):
    """Everything the analysis pipeline needs about one run."""

    model_config = ConfigDict(extra="allow")

    run: Run
    graph: ExecutionGraph
    project_name: str | None = None
