"""The end-to-end analysis pipeline.

    trace file -> ingest -> reconstruct -> detect -> diagnose

One place, so the API server, the CLI and the benchmark all run the same code.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Sequence

from pydantic import BaseModel, Field

from .detection import DetectionConfig, Detector
from .diagnosis import DiagnosisConfig, DiagnosisEngine
from .models import (
    Diagnosis,
    Evaluation,
    Evidence,
    ExecutionGraph,
    Failure,
    Run,
)
from .reconstruction import build_graph
from .storage.base import Store
from .storage.ingest import IngestResult, ingest_directory, ingest_trace_file


class AnalysisBundle(BaseModel):
    run: Run
    graph: ExecutionGraph
    failures: list[Failure] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    diagnosis: Diagnosis | None = None
    duration_ms: float | None = None
    notes: list[str] = Field(default_factory=list)

    @property
    def failure_count(self) -> int:
        return len(self.failures)


class AnalysisPipeline:
    def __init__(
        self,
        store: Store,
        *,
        detector: Detector | None = None,
        diagnostician: DiagnosisEngine | None = None,
    ) -> None:
        self.store = store
        self.detector = detector or Detector(DetectionConfig())
        self.diagnostician = diagnostician or DiagnosisEngine(DiagnosisConfig())

    # -- from the store ----------------------------------------------------
    def load(self, run_id: str) -> tuple[Run, ExecutionGraph]:
        run = self.store.get_run(run_id)
        if run is None:
            raise LookupError(f"unknown run {run_id!r}")
        graph = build_graph(
            run,
            self.store.list_spans(run_id),
            self.store.list_events(run_id),
            self.store.list_evaluations(run_id),
        )
        return run, graph

    def analyze_run(self, run_id: str, *, persist: bool = True) -> AnalysisBundle:
        started = time.perf_counter()
        run, graph = self.load(run_id)

        detection = self.detector.detect(run, graph)
        diagnosis = self.diagnostician.diagnose(run, graph, detection.failures, detection.evidence)

        if persist:
            # One call, one transaction: a run never has half its analysis.
            self.store.replace_analysis(run_id, detection.evidence, detection.failures, diagnosis)

        return AnalysisBundle(
            run=run,
            graph=graph,
            failures=detection.failures,
            evidence=list(detection.evidence),
            diagnosis=diagnosis,
            duration_ms=round((time.perf_counter() - started) * 1000, 3),
            notes=list(detection.notes),
        )

    # -- from trace files --------------------------------------------------
    def ingest_and_analyze_file(self, path: str | Path) -> tuple[IngestResult, AnalysisBundle]:
        result = ingest_trace_file(path, self.store)
        return result, self.analyze_run(result.run_id)

    def ingest_and_analyze_directory(self, root: str | Path) -> list[AnalysisBundle]:
        report = ingest_directory(root, self.store)
        return [self.analyze_run(run_id) for run_id in report.run_ids]

    # -- re-analysis -
    def rediagnose(
        self,
        run_id: str,
        failures: Sequence[Failure],
        evidence: Sequence[Evidence],
        *,
        persist: bool = True,
    ) -> Diagnosis:
        run, graph = self.load(run_id)
        diagnosis = self.diagnostician.diagnose(run, graph, failures, evidence)
        if persist:
            self.store.save_diagnosis(diagnosis)
        return diagnosis


def analyze_evaluations(graph: ExecutionGraph) -> list[Evaluation]:
    return list(graph.evaluations)


__all__ = ["AnalysisBundle", "AnalysisPipeline", "analyze_evaluations"]
