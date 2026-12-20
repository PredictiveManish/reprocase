"""Evidence-backed root-cause analysis.

The engine answers three questions and keeps them apart:

* **Symptom** — what the developer noticed (a wrong final answer, a crash).
* **Suspected cause** — the earliest operation whose recorded behaviour is
  demonstrably wrong, ranked against alternatives.
* **Confirmed cause** — only after a counterfactual check. Replaying the run
  with the operation corrected, or running an approved regression test, either
  removes the symptom or does not. Nothing else promotes a cause.

What this engine will not do:

* claim that temporal precedence is causation (``temporal_only`` is set and
  stated as a caveat when ordering is all we have);
* return a cause without evidence ids;
* return a confident answer when the evidence is ambiguous — it returns
  ``inconclusive`` instead, with the ambiguity spelled out.
"""

from __future__ import annotations

import uuid
from typing import Any, Protocol, Sequence

from pydantic import BaseModel, Field

from ..models import (
    CauseCandidate,
    CauseStatus,
    Certainty,
    Diagnosis,
    Evidence,
    ExecutionGraph,
    Failure,
    FailureCategory,
    Relation,
    Run,
    Severity,
    Span,
    Verification,
)

#: A candidate must reach this normalised score to be reported as suspected.
CANDIDATE_THRESHOLD = 0.34
#: Two candidates this close are reported as ambiguous, not ranked arbitrarily.
AMBIGUITY_MARGIN = 0.06
#: Confidence ceiling before a counterfactual check. Never 1.0 on correlation.
UNVERIFIED_CEILING = 0.82

_RELATION_WEIGHT = {
    Relation.SAME_OPERATION: 0.30,
    Relation.CAUSAL_ANCESTOR: 0.34,
    Relation.DECLARED_DEPENDENCY: 0.30,
    Relation.TEMPORAL_PREDECESSOR: 0.10,
    Relation.DOWNSTREAM: 0.0,
}

_CERTAINTY_WEIGHT = {
    Certainty.OBSERVED: 0.20,
    Certainty.INFERRED: 0.12,
    Certainty.WEAK: 0.0,
}

#: Categories that describe the *end* of an execution rather than a wrong
#: operation. These are symptoms by nature, not causes.
SYMPTOM_CATEGORIES = {
    FailureCategory.EXECUTION_TERMINATION,
    FailureCategory.MISSING_TASK_COMPLETION,
}


class EvidenceSummarizer(Protocol):
    """Optional narrative layer.

    A summarizer may only rewrite ``narrative``. It is handed the diagnosis that
    the deterministic engine already produced and cannot change its status,
    confidence or candidates — see :func:`apply_narrative`.
    """

    def __call__(self, diagnosis: Diagnosis, evidence: Sequence[Evidence]) -> str: ...


class DiagnosisConfig(BaseModel):
    candidate_threshold: float = CANDIDATE_THRESHOLD
    ambiguity_margin: float = AMBIGUITY_MARGIN
    max_evidence: int = 20


class DiagnosisResult(BaseModel):
    diagnosis: Diagnosis
    evidence: list[Evidence] = Field(default_factory=list)


class DiagnosisEngine:
    def __init__(
        self,
        config: DiagnosisConfig | None = None,
        summarizer: EvidenceSummarizer | None = None,
    ) -> None:
        self.config = config or DiagnosisConfig()
        self.summarizer = summarizer

    # -- entry point -
    def diagnose(
        self,
        run: Run,
        graph: ExecutionGraph,
        failures: Sequence[Failure],
        evidence: Sequence[Evidence] = (),
    ) -> Diagnosis:
        evidence_by_id = {e.id: e for e in evidence}

        if not failures:
            return self._no_failure(run)

        symptom = self._pick_symptom(failures, graph)
        earliest = self._earliest_divergence(failures, graph)
        candidates = self._build_candidates(failures, symptom, graph, run)

        temporal_only = not any(
            c.relation
            in (Relation.SAME_OPERATION, Relation.CAUSAL_ANCESTOR, Relation.DECLARED_DEPENDENCY)
            for c in candidates
        )

        primary, status, caveats, confidence = self._decide(candidates, temporal_only)
        downstream = self._downstream_impact(primary, symptom, graph)

        evidence_ids = _collect_evidence(primary, symptom, self.config.max_evidence)

        diagnosis = Diagnosis(
            id="diag_" + uuid.uuid4().hex[:12],
            run_id=run.id,
            symptom_failure_id=symptom.id,
            symptom=symptom.title,
            symptom_span_id=symptom.span_id,
            earliest_divergence_span_id=earliest.id if earliest else None,
            earliest_divergence=self._earliest_divergence_label(failures, graph, earliest),
            cause_status=status,
            confidence=confidence,
            candidates=candidates,
            primary_cause=primary,
            downstream_impact=downstream,
            evidence_ids=evidence_ids,
            caveats=caveats,
            temporal_only=temporal_only,
            narrative=None,
        )

        if self.summarizer is not None:
            try:
                diagnosis.narrative = apply_narrative(diagnosis, self.summarizer, evidence_by_id)
            except Exception as err:  # a summarizer is never load-bearing
                diagnosis.caveats.append(
                    f"narrative summarizer failed ({type(err).__name__}); "
                    "the structured diagnosis is unaffected"
                )
        else:
            diagnosis.narrative = _default_narrative(diagnosis, evidence_by_id)
        return diagnosis

    # -- steps -
    def _no_failure(self, run: Run) -> Diagnosis:
        return Diagnosis(
            id="diag_" + uuid.uuid4().hex[:12],
            run_id=run.id,
            symptom="no failure detected",
            cause_status=CauseStatus.INCONCLUSIVE,
            confidence=0.0,
            caveats=[
                "No deterministic rule fired for this run. That is not proof the run was "
                "correct: the current rule set only detects failures that are visible as "
                "errors, contract violations or failed assertions.",
            ],
            narrative="No failure was detected by the deterministic rules.",
        )

    def _pick_symptom(self, failures: Sequence[Failure], graph: ExecutionGraph) -> Failure:
        """The failure a developer would have noticed first at the end of the run."""

        def score(failure: Failure) -> tuple[int, int, int]:
            terminal = 1 if failure.category in SYMPTOM_CATEGORIES else 0
            severity = Severity(failure.severity).rank
            position = graph.index_of(failure.span_id) if failure.span_id else len(graph.order)
            return (terminal, severity, position)

        return max(failures, key=score)

    def _earliest_divergence(
        self, failures: Sequence[Failure], graph: ExecutionGraph
    ) -> Span | None:
        """Earliest operation in observation order that carries a failure."""
        span_failures = [f for f in failures if f.span_id and graph.span(f.span_id)]
        if not span_failures:
            return None
        span_failures.sort(key=lambda f: graph.index_of(f.span_id))
        return graph.span(span_failures[0].span_id)

    def _earliest_divergence_label(
        self, failures: Sequence[Failure], graph: ExecutionGraph, span: Span | None
    ) -> str | None:
        if span is not None:
            return f"{span.name} ({span.operation})"
        omissions = [
            f.attributes.get("expected_tool") or f.attributes.get("required_final_span")
            for f in failures
            if f.span_id is None
        ]
        omissions = [o for o in omissions if o]
        if omissions:
            return f"{omissions[0]} (never ran)"
        return None

    def _build_candidates(
        self,
        failures: Sequence[Failure],
        symptom: Failure,
        graph: ExecutionGraph,
        run: Run | None = None,
    ) -> list[CauseCandidate]:
        symptom_index = graph.index_of(symptom.span_id) if symptom.span_id else len(graph.order)
        raw: list[tuple[Failure, Relation]] = []

        for failure in failures:
            if failure.id == symptom.id:
                continue
            relation = self._relation(failure, symptom, graph, run)
            if relation == Relation.DOWNSTREAM:
                continue
            raw.append((failure, relation))

        # A state transition that merely restates an omission is the same defect
        # seen from the other side: "X never ran" and "Y ran without X". The
        # omission names the operation that should have run, so it wins.
        expected_tool = symptom.attributes.get("expected_tool")
        if expected_tool:
            raw = [
                (failure, relation)
                for failure, relation in raw
                if not (
                    failure.category == FailureCategory.UNEXPECTED_STATE_TRANSITION
                    and failure.attributes.get("prerequisite") == expected_tool
                )
            ]

        # When nothing else qualifies, the symptom itself is the operation we can
        # point at (a wrong argument, a bad payload, an operation that never ran).
        if not raw and (symptom.span_id or expected_tool):
            raw.append((symptom, Relation.SAME_OPERATION))

        scored: list[CauseCandidate] = []
        for failure, relation in raw:
            score = _RELATION_WEIGHT[relation] + _CERTAINTY_WEIGHT[Certainty(failure.certainty)]
            score += 0.10 * (Severity(failure.severity).rank / 4.0)
            position = graph.index_of(failure.span_id) if failure.span_id else symptom_index
            # Earlier is a better cause, but only mildly: precedence is not proof.
            score += 0.10 * max(0.0, 1.0 - (position / max(1, symptom_index + 1)))
            span = graph.span(failure.span_id)
            operation = span.operation if span else failure.attributes.get("expected_tool")
            caveats: list[str] = []
            if relation == Relation.TEMPORAL_PREDECESSOR:
                caveats.append(
                    "linked by observation order only; the trace does not declare a "
                    "dependency between this operation and the symptom"
                )
            if Certainty(failure.certainty) == Certainty.WEAK:
                caveats.append("detection certainty is weak for this failure")
            scored.append(
                CauseCandidate(
                    span_id=failure.span_id,
                    operation=operation,
                    failure_id=failure.id,
                    category=failure.category,
                    title=failure.title,
                    relation=relation,
                    score=round(score, 4),
                    evidence_ids=list(failure.evidence_ids),
                    caveats=caveats,
                )
            )

        scored.sort(key=lambda c: c.score, reverse=True)
        return scored

    def _relation(
        self,
        failure: Failure,
        symptom: Failure,
        graph: ExecutionGraph,
        run: Run | None = None,
    ) -> Relation:
        if failure.span_id and symptom.span_id:
            relation = graph.causal_relation(failure.span_id, symptom.span_id)
            if relation == "same":
                return Relation.SAME_OPERATION
            if relation == "parentage":
                return Relation.CAUSAL_ANCESTOR
            if relation == "dependency":
                return Relation.DECLARED_DEPENDENCY

        # A run-level failure whose error is the very exception recorded on a
        # span is the same event, not merely a later one.
        if run is not None and symptom.span_id is None and failure.span_id and run.error:
            span = graph.span(failure.span_id)
            if (
                span is not None
                and span.error is not None
                and span.error.type == run.error.type
                and span.error.message == run.error.message
            ):
                return Relation.SAME_OPERATION

        failure_index = graph.index_of(failure.span_id) if failure.span_id else -1
        symptom_index = graph.index_of(symptom.span_id) if symptom.span_id else len(graph.order)
        if failure_index >= 0 and failure_index < symptom_index:
            return Relation.TEMPORAL_PREDECESSOR
        if failure.span_id is None and symptom.span_id is not None:
            # An omission (a call that never happened) is upstream of what
            # continued without it. We do not claim a span for it.
            return Relation.TEMPORAL_PREDECESSOR
        return Relation.DOWNSTREAM

    def _decide(
        self, candidates: Sequence[CauseCandidate], temporal_only: bool
    ) -> tuple[CauseCandidate | None, CauseStatus, list[str], float]:
        caveats: list[str] = []

        if not candidates:
            caveats.append(
                "no operation-level failure precedes the symptom, so the trace does not "
                "localise a cause. More instrumentation or a run contract is needed."
            )
            return None, CauseStatus.INCONCLUSIVE, caveats, 0.0

        primary = candidates[0]
        if primary.score < self.config.candidate_threshold:
            caveats.append(
                f"the best candidate scored {primary.score:.2f}, below the "
                f"{self.config.candidate_threshold:.2f} reporting threshold"
            )
            return primary, CauseStatus.INCONCLUSIVE, caveats, round(primary.score * 0.5, 3)

        ambiguous = [
            c
            for c in candidates[1:]
            if c.span_id != primary.span_id
            and (primary.score - c.score) < self.config.ambiguity_margin
        ]
        if ambiguous:
            names = ", ".join(f"{c.operation or c.span_id} ({c.score:.2f})" for c in ambiguous[:3])
            caveats.append(
                "several candidates are equally supported by the evidence "
                f"({names}); the trace cannot separate them, so no single cause is asserted"
            )
            return primary, CauseStatus.INCONCLUSIVE, caveats, round(primary.score * 0.6, 3)

        confidence = min(UNVERIFIED_CEILING, 0.45 + 0.4 * primary.score)
        if temporal_only:
            caveats.append(
                "this is a temporal correlation, not a proven dependency: the failing "
                "operations are not in a declared parent-child relationship. Confirm with a "
                "replay before treating it as the cause."
            )
            confidence = min(confidence, 0.6)
        if primary.caveats:
            caveats.extend(primary.caveats)
        if primary.span_id is None and primary.operation:
            caveats.append(
                f"the primary cause is an omission: {primary.operation!r} never ran, so there is "
                "no span to point at. The evidence is the declared contract plus the operations "
                "that continued without it."
            )
        caveats.append(
            "status is 'suspected' until a replay or regression test shows that correcting "
            "this operation removes the symptom"
        )
        return primary, CauseStatus.SUSPECTED, caveats, round(confidence, 3)

    def _downstream_impact(
        self, primary: CauseCandidate | None, symptom: Failure, graph: ExecutionGraph
    ) -> list[str]:
        if primary is None or primary.span_id is None:
            return [symptom.span_id] if symptom.span_id else []
        impacted: list[str] = []
        for span_id in graph.descendants(primary.span_id):
            span = graph.span(span_id)
            if span is not None and (span.failed or span.is_tool):
                impacted.append(span_id)
        start = graph.index_of(primary.span_id)
        for span in graph.walk()[start + 1 :]:
            if span.failed and span.id not in impacted:
                impacted.append(span.id)
        return impacted


# ---------------
# Verification
# ---------------
def confirm(
    diagnosis: Diagnosis,
    *,
    method: str,
    passed: bool,
    detail: str,
    counterfactual: bool = False,
    replay_session_id: str | None = None,
    regression_test_id: str | None = None,
) -> Diagnosis:
    """Record a verification result, and promote to ``confirmed`` only when it
    is a real counterfactual.

    Two different claims are made by two different checks:

    * **Reproduction** (``counterfactual=False``) — replaying the run shows the
      same failure again. That proves the failure is deterministic and the
      localisation is reachable. It does *not* prove the named operation is the
      cause, so the status stays ``suspected`` and confidence only moves a
      little.
    * **Counterfactual** (``counterfactual=True``) — a regression test that
      encodes the corrected behaviour fails on the faulty version and passes on
      the fixed one. Only then is the cause ``confirmed``.
    """
    verification = Verification(
        method=method,  # type: ignore[arg-type]
        passed=passed,
        replay_session_id=replay_session_id,
        regression_test_id=regression_test_id,
        detail=detail,
    )
    diagnosis.verification = verification

    if passed and counterfactual and diagnosis.cause_status in (
        CauseStatus.SUSPECTED,
        CauseStatus.INCONCLUSIVE,
    ):
        diagnosis.cause_status = CauseStatus.CONFIRMED
        diagnosis.confidence = max(0.9, diagnosis.confidence)
        diagnosis.caveats = [
            c for c in diagnosis.caveats if "status is 'suspected'" not in c
        ] + [f"cause confirmed by counterfactual {method}: {detail}"]
    elif passed and not counterfactual:
        diagnosis.confidence = max(diagnosis.confidence, 0.75)
        diagnosis.caveats.append(
            f"{method} reproduced the failure ({detail}). Reproduction shows the failure is "
            "deterministic; it does not by itself prove this operation is the cause. A "
            "counterfactual check (regression test on a fixed build) is still needed."
        )
    elif not passed:
        diagnosis.caveats.append(
            f"verification by {method} did not reproduce or resolve the failure ({detail}); "
            "the cause remains suspected"
        )
    return diagnosis


# ---------------
# Narrative
# ---------------
def apply_narrative(
    diagnosis: Diagnosis,
    summarizer: EvidenceSummarizer,
    evidence_by_id: dict[str, Evidence],
) -> str:
    """Call the summarizer and discard any attempt to change the verdict."""
    before = (
        diagnosis.cause_status,
        diagnosis.confidence,
        [c.span_id for c in diagnosis.candidates],
    )
    text = summarizer(diagnosis, list(evidence_by_id.values()))
    after = (
        diagnosis.cause_status,
        diagnosis.confidence,
        [c.span_id for c in diagnosis.candidates],
    )
    if before != after:  # pragma: no cover - defensive
        diagnosis.cause_status, diagnosis.confidence, _ = before
        raise RuntimeError(
            "the evidence summarizer modified the verdict; only the deterministic engine "
            "may set cause status, confidence or candidates"
        )
    return text


def _collect_evidence(
    primary: CauseCandidate | None, symptom: Failure, limit: int
) -> list[str]:
    ids: list[str] = []
    for source in (primary.evidence_ids if primary else [], symptom.evidence_ids):
        for evidence_id in source:
            if evidence_id not in ids:
                ids.append(evidence_id)
    return ids[:limit]


def _default_narrative(diagnosis: Diagnosis, evidence_by_id: dict[str, Evidence]) -> str:
    """A readable summary built only from recorded facts."""
    lines: list[str] = []
    lines.append(f"Symptom: {diagnosis.symptom}.")
    if diagnosis.earliest_divergence:
        lines.append(f"Earliest observed divergence: {diagnosis.earliest_divergence}.")
    if diagnosis.primary_cause is not None:
        cause = diagnosis.primary_cause
        lines.append(
            f"Most supported cause ({cause.relation}, score {cause.score:.2f}): "
            f"{cause.operation or cause.span_id} — {cause.title}."
        )
    else:
        lines.append("No operation in the trace is supported as a cause.")
    if diagnosis.downstream_impact:
        lines.append(f"{len(diagnosis.downstream_impact)} downstream operation(s) were affected.")
    cited = [evidence_by_id[i] for i in diagnosis.evidence_ids if i in evidence_by_id][:6]
    if cited:
        lines.append("Evidence:")
        for item in cited:
            locator = f" [{item.locator}]" if item.locator else ""
            lines.append(f"  - {item.description}{locator}")
    lines.append(f"Status: {diagnosis.cause_status} (confidence {diagnosis.confidence:.2f}).")
    return "\n".join(lines)


__all__ = [
    "CANDIDATE_THRESHOLD",
    "DiagnosisConfig",
    "DiagnosisEngine",
    "DiagnosisResult",
    "EvidenceSummarizer",
    "apply_narrative",
    "confirm",
]
