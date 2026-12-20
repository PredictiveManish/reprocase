"""Trajectory reconstruction.

Turns the flat set of persisted records into a graph plus an observed timeline.

Invariants this module enforces:

1. Every span appears exactly once in ``order``.
2. ``parents[span_id]`` is the *declared* parent, or ``None`` when the span is a
   root or when its declared parent is missing from the trace (an orphan — the
   span is kept, attached to the root level, and flagged).
3. Cycles in the declared parentage are broken deterministically and recorded in
   ``warnings``; they never silently disappear.
4. Observation order (``seq``) and causal order (parentage) stay separate.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from ..models import Evaluation, ExecutionGraph, Observation, Run, Span, SpanEvent, SpanNode


def build_graph(
    run: Run,
    spans: Sequence[Span],
    events: Sequence[SpanEvent] = (),
    evaluations: Sequence[Evaluation] = (),
) -> ExecutionGraph:
    warnings: list[str] = []

    # Timeline order follows when each operation started; ``seq`` only breaks
    # ties. A parent span closes last but is the earliest operation.
    ordered = sorted(spans, key=lambda s: (s.started_at, s.seq))
    by_id = {s.id: s for s in ordered}

    parents: dict[str, str | None] = {}
    orphans: list[str] = []
    for span in ordered:
        declared = span.parent_span_id
        if declared is None:
            parents[span.id] = None
        elif declared in by_id:
            parents[span.id] = declared
        else:
            parents[span.id] = None
            orphans.append(span.id)
            warnings.append(
                f"span {span.name!r} ({span.id}) declares parent {declared} which is not in the trace"
            )

    # Break parentage cycles deterministically (keep the earliest observed span).
    for span in ordered:
        seen = [span.id]
        current = parents.get(span.id)
        while current:
            if current in seen:
                cycle = seen[seen.index(current) :]
                parents[span.id] = None
                warnings.append(
                    "parent cycle detected involving "
                    + ", ".join(cycle)
                    + f"; {span.id} was promoted to a root"
                )
                break
            seen.append(current)
            current = parents.get(current)

    children: dict[str, list[str]] = {}
    roots: list[Span] = []
    for span in ordered:
        parent = parents.get(span.id)
        if parent is None:
            roots.append(span)
        else:
            children.setdefault(parent, []).append(span.id)

    def build_node(span: Span, depth: int) -> SpanNode:
        node = SpanNode(
            span=span,
            depth=depth,
            orphan=span.id in orphans,
            children=[build_node(by_id[c], depth + 1) for c in children.get(span.id, [])],
        )
        return node

    root_nodes = [build_node(span, 0) for span in roots]

    observations: list[Observation] = []
    for span in ordered:
        observations.append(
            Observation(
                seq=span.seq,
                kind="span",
                span_id=span.id,
                label=span.name,
                timestamp=span.started_at,
                detail={"kind": str(span.kind), "status": str(span.status)},
            )
        )
    for event in events:
        observations.append(
            Observation(
                seq=event.seq,
                kind="event",
                span_id=event.span_id,
                label=event.type,
                timestamp=event.timestamp,
                detail=event.payload,
            )
        )
    for evaluation in evaluations:
        observations.append(
            Observation(
                seq=evaluation.seq,
                kind="evaluation",
                span_id=evaluation.span_id,
                label=evaluation.name,
                timestamp=evaluation.timestamp,
                detail={"passed": evaluation.passed},
            )
        )
    observations.sort(key=lambda o: o.seq)

    return ExecutionGraph(
        run_id=run.id,
        roots=root_nodes,
        flat=ordered,
        order=[s.id for s in ordered],
        parents=parents,
        observations=observations,
        orphans=orphans,
        warnings=warnings,
        events=list(events),
        evaluations=list(evaluations),
    )


def duplicate_operations(graph: ExecutionGraph) -> dict[str, list[str]]:
    """Operations that ran more than once, in observation order."""
    counts: dict[str, list[str]] = {}
    for span in graph.walk():
        counts.setdefault(span.operation, []).append(span.id)
    return {name: ids for name, ids in counts.items() if len(ids) > 1}


def first_divergence_candidates(graph: ExecutionGraph) -> Iterable[Span]:
    """Spans that carry an observable sign of going wrong, earliest first."""
    for span in graph.walk():
        if span.failed:
            yield span
