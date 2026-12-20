"""Failure detection engine.

Runs the deterministic rule set against a reconstructed execution and returns
failures, each with evidence ids and a stable detection-method string.

Design rules:

* Deterministic only. No model call happens here, so results are reproducible
  and a benchmark number means something.
* Conservative. A rule that needs a fact the trace does not contain does not
  fire; a missing contract is not a failure.
* Non-destructive. Detection writes derived records; it never mutates the trace.
"""

from __future__ import annotations

from typing import Any, Sequence

from pydantic import BaseModel, Field, ValidationError

from ..models import (
    Evaluation,
    ExecutionGraph,
    Failure,
    Run,
    RunContract,
    Severity,
    Span,
)
from ..storage.base import Store
from .evidence import EvidenceBuilder
from .rules import ALL_RULES, RuleContext


class DetectionConfig(BaseModel):
    max_retries: int = 3
    default_tool_timeout_ms: int = 5000
    require_final_span: bool = True
    enabled_rules: list[str] | None = None


class DetectionResult(BaseModel):
    run_id: str
    failures: list[Failure] = Field(default_factory=list)
    evidence: list[Any] = Field(default_factory=list)
    contract: RunContract | None = None
    contract_error: str | None = None
    notes: list[str] = Field(default_factory=list)
    rules_run: list[str] = Field(default_factory=list)

    @property
    def failure_count(self) -> int:
        return len(self.failures)

    def by_category(self) -> dict[str, list[Failure]]:
        out: dict[str, list[Failure]] = {}
        for failure in self.failures:
            out.setdefault(str(failure.category), []).append(failure)
        return out


class Detector:
    """Applies the rule set to one run."""

    def __init__(self, config: DetectionConfig | None = None) -> None:
        self.config = config or DetectionConfig()

    def detect(
        self,
        run: Run,
        graph: ExecutionGraph,
        evaluations: Sequence[Evaluation] | None = None,
    ) -> DetectionResult:
        evidence = EvidenceBuilder(run.id)
        contract, contract_error = _parse_contract(run.contract)

        ctx = RuleContext(
            run=run,
            graph=graph,
            contract=contract,
            evidence=evidence,
            max_retries=self.config.max_retries,
            default_tool_timeout_ms=self.config.default_tool_timeout_ms,
            require_final_span=self.config.require_final_span,
        )
        if contract_error:
            ctx.notes.append(
                f"run contract could not be validated ({contract_error}); "
                "contract-dependent rules were skipped"
            )

        enabled = self.config.enabled_rules or list(ALL_RULES)
        rules_run: list[str] = []
        failures: list[Failure] = []
        for name in enabled:
            rule = ALL_RULES.get(name)
            if rule is None:
                ctx.notes.append(f"unknown rule {name!r} in config.enabled_rules; ignored")
                continue
            rules_run.append(name)
            try:
                failures.extend(rule(ctx))
            except Exception as err:  # a broken rule must not lose the other results
                ctx.notes.append(f"rule {name!r} failed: {type(err).__name__}: {err}")

        failures = _dedupe(failures)
        failures = _order(failures, graph)

        return DetectionResult(
            run_id=run.id,
            failures=failures,
            evidence=evidence.items,
            contract=contract,
            contract_error=contract_error,
            notes=ctx.notes,
            rules_run=rules_run,
        )

    def detect_and_persist(
        self, run: Run, graph: ExecutionGraph, store: Store
    ) -> DetectionResult:
        result = self.detect(run, graph)
        store.clear_analysis(run.id)
        store.save_evidence(result.evidence)
        store.save_failures(result.failures)
        return result


def _parse_contract(raw: dict[str, Any] | None) -> tuple[RunContract | None, str | None]:
    if not raw:
        return None, None
    try:
        return RunContract.model_validate(raw), None
    except ValidationError as err:
        return None, str(err).splitlines()[0]


def _dedupe(failures: list[Failure]) -> list[Failure]:
    seen: set[tuple[str, str | None, str]] = set()
    out: list[Failure] = []
    for failure in failures:
        key = (str(failure.category), failure.span_id, failure.title)
        if key in seen:
            continue
        seen.add(key)
        out.append(failure)
    return out


def _order(failures: list[Failure], graph: ExecutionGraph) -> list[Failure]:
    """Most severe first; within a severity, earliest observed first."""

    def key(failure: Failure) -> tuple[int, int]:
        position = graph.index_of(failure.span_id) if failure.span_id else len(graph.order)
        return (-Severity(failure.severity).rank, position)

    return sorted(failures, key=key)


__all__ = ["Detector", "DetectionConfig", "DetectionResult"]
