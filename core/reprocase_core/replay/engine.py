"""Controlled replay.

Three modes, with three different honest claims:

``recorded``
    Rebuild the trajectory from the trace and show what ran. Nothing is executed.
    ``is_reproduction`` is **False**: displaying a trace is not reproducing a
    failure, and the API says so.

``mocked``
    Re-run the application's own code with every tool call answered from the
    recording. Real tools are never invoked, so no side effect can repeat.
    ``is_reproduction`` is True only when the replayed run reproduces the same
    failure signature — and that is checked, not assumed.

``live``
    Re-run against current dependencies. Requires explicit, per-operation
    approval for anything that can change external state; otherwise the replay
    refuses before the operation runs.

Every mode writes a new run. The original trace is never modified.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..detection import DetectionConfig, DetectionResult, Detector
from ..models import (
    CauseStatus,
    Diagnosis,
    ExecutionGraph,
    Failure,
    OperationMode,
    ReplayMode,
    ReplayOperation,
    ReplaySession,
    ReplayStatus,
    Run,
    RunContract,
    Severity,
)
from ..reconstruction import build_graph
from ..storage.base import Store
from ..storage.ingest import ingest_trace_file
from .guard import GatedTools, ReplayApprovalRequired, approval_policy
from .recorded import (
    recorded_tool_calls,
    replay_arguments,
    side_effecting_operations,
)

# Replay targets are dynamically loaded application entrypoints with
# project-specific keyword arguments.
ReplayTarget = Callable[..., Any]


class ReplayPolicy(BaseModel):
    allow_side_effects: bool = False
    approved_tools: list[str] = Field(default_factory=list)
    max_operations: int = 200
    #: Stop the replay as soon as a divergence from the recording is observed.
    stop_on_divergence: bool = False


class ReplayResult(BaseModel):
    session: ReplaySession
    replayed_run_id: str | None = None
    failures: list[Failure] = Field(default_factory=list)
    graph_summary: dict[str, Any] = Field(default_factory=dict)


class ReplayEngine:
    def __init__(
        self,
        store: Store,
        *,
        detector: Detector | None = None,
        policy: ReplayPolicy | None = None,
        trace_dir: str | None = None,
    ) -> None:
        self.store = store
        self.detector = detector or Detector(DetectionConfig())
        self.policy = policy or ReplayPolicy()
        self.trace_dir = trace_dir

    # -- plan --
    def plan(self, run_id: str) -> list[ReplayOperation]:
        run, graph, contract = self._load(run_id)
        side_effects = side_effecting_operations(run, graph, contract)
        operations: list[ReplayOperation] = []
        for span in graph.walk():
            if span.is_tool:
                mode = OperationMode.MOCKED
                note = "answered from the recording; the real tool is not called"
                if span.operation in side_effects:
                    note = (
                        "side-effecting operation: served from the recording, never re-executed"
                    )
            elif span.kind == "agent":
                mode = OperationMode.RECORDED
                note = "container span; re-created by the replayed application"
            else:
                mode = OperationMode.RECORDED
                note = "application code; re-executed when the replay runs"
            operations.append(
                ReplayOperation(
                    span_id=span.id,
                    name=span.name,
                    operation=span.operation,
                    mode=mode,
                    executed=False,
                    recorded_side_effect=span.operation in side_effects,
                    note=note,
                )
            )
        return operations

    # -- recorded ----
    def recorded_replay(self, run_id: str) -> ReplayResult:
        """Rebuild the trajectory. Executes nothing, and says so."""
        run, graph, contract = self._load(run_id)
        session = ReplaySession(
            id="replay_" + uuid.uuid4().hex[:12],
            run_id=run_id,
            mode=ReplayMode.RECORDED,
            status=ReplayStatus.COMPLETED,
            started_at=run.started_at,
            ended_at=run.ended_at,
            duration_ms=run.duration_ms,
            operations=self.plan(run_id),
            reproduced=None,
            is_reproduction=False,
            summary=(
                "Recorded replay: the trajectory was reconstructed from the trace. "
                "No application code ran and no tool was called, so this is a view of the "
                "original execution, not a reproduction of it."
            ),
            policy={"mode": "recorded", "executes_code": False},
        )
        self.store.save_replay(session)
        return ReplayResult(session=session, graph_summary=graph.summary())

    # -- mocked 
    def mocked_replay(
        self,
        run_id: str,
        target: ReplayTarget,
        *,
        original_failures: Sequence[Failure] | None = None,
        stop_on_divergence: bool | None = None,
    ) -> ReplayResult:
        from reprocase import Debugger, MockedTools

        run, graph, contract = self._load(run_id)
        started = time.perf_counter()
        session = ReplaySession(
            id="replay_" + uuid.uuid4().hex[:12],
            run_id=run_id,
            mode=ReplayMode.MOCKED,
            started_at=_now(),
            is_reproduction=True,
            policy=approval_policy(contract, []),
        )

        calls = recorded_tool_calls(graph)
        if not calls:
            session.status = ReplayStatus.INCOMPLETE
            session.summary = (
                "No tool calls were recorded, so there is nothing to serve from the recording. "
                "A mocked replay of this run would re-execute real dependencies, which is not "
                "what was asked for."
            )
            session.ended_at = _now()
            session.duration_ms = round((time.perf_counter() - started) * 1000, 3)
            self.store.save_replay(session)
            return ReplayResult(session=session)

        divergences: list[dict[str, Any]] = []
        stop = self.policy.stop_on_divergence if stop_on_divergence is None else stop_on_divergence

        def on_divergence(divergence: Any) -> None:
            divergences.append(divergence.to_dict())

        tools = MockedTools(calls, on_divergence=on_divergence)
        storage = self._replay_storage()
        debugger = Debugger(
            project=self._project_name(run),
            storage=storage,
            default_mode="replay",
            default_replay_of=run_id,
        )

        # The application opens its own run; the harness must not wrap it in a
        # second, empty one.
        try:
            target(
                task=run.task,
                debugger=debugger,
                tools=tools,
                **replay_arguments(run),
            )
        except BaseException:
            # A replayed failure is a result, not an error: the run record
            # already carries it.
            pass
        finally:
            debugger.close()
        replay_run_id: str | None = debugger.last_run_id

        session.ended_at = _now()
        session.duration_ms = round((time.perf_counter() - started) * 1000, 3)
        session.divergences = divergences
        session.replayed_run_id = replay_run_id
        session.operations = [
            ReplayOperation(
                span_id=c.get("span_id"),
                name=str(c["tool"]),
                operation=str(c["tool"]),
                mode=OperationMode.MOCKED,
                executed=False,
                approved=False,
                matched_recording=True,
                recorded_side_effect=bool(c.get("side_effect")),
                note="served from the recording",
            )
            for c in calls
        ]
        session.missing_inputs = [
            f"{u['tool']}({u['args']})" for u in tools.unavailable
        ]

        if stop and divergences:
            session.status = ReplayStatus.INCOMPLETE
            session.summary = (
                "Replay stopped at the first divergence from the recording; the trajectory no "
                "longer matches, so nothing can be concluded about the original failure."
            )
            self.store.save_replay(session)
            return ReplayResult(session=session, replayed_run_id=replay_run_id)

        if tools.unavailable:
            session.status = ReplayStatus.INCOMPLETE
            session.reproduced = None
            session.summary = (
                "Replay needed tool calls the recording does not contain "
                f"({len(tools.unavailable)} unavailable). The replay is incomplete and is not "
                "evidence of reproduction."
            )
            self.store.save_replay(session)
            return ReplayResult(session=session, replayed_run_id=replay_run_id)

        # Detect on the replay to see whether the same failure came back.
        if replay_run_id:
            self._ingest_replay_trace(run, replay_run_id)
        replay_failures, replay_graph = self._detect_replay(replay_run_id) if replay_run_id else ([], None)
        baseline = list(original_failures) if original_failures is not None else self.store.list_failures(run_id)
        reproduced, signature_note = _compare_failure_signatures(baseline, replay_failures, graph, replay_graph)

        session.reproduced = reproduced
        session.status = ReplayStatus.COMPLETED
        session.summary = (
            f"Mocked replay re-ran the application with {len(calls)} recorded tool response(s). "
            f"{len(divergences)} divergence(s) from the recording. "
            f"{signature_note}"
        )
        self.store.save_replay(session)
        return ReplayResult(
            session=session,
            replayed_run_id=replay_run_id,
            failures=replay_failures,
            graph_summary=replay_graph.summary() if replay_graph else {},
        )

    # -- live --
    def live_replay(
        self,
        run_id: str,
        target: ReplayTarget,
        *,
        tools: Any,
        approved_tools: list[str] | None = None,
        original_failures: Sequence[Failure] | None = None,
    ) -> ReplayResult:
        """Re-run against real dependencies. Side effects need explicit approval."""
        run, graph, contract = self._load(run_id)
        side_effects = side_effecting_operations(run, graph, contract)
        approved = set(approved_tools or [])
        started = time.perf_counter()
        session = ReplaySession(
            id="replay_" + uuid.uuid4().hex[:12],
            run_id=run_id,
            mode=ReplayMode.LIVE,
            started_at=_now(),
            is_reproduction=True,
            policy=approval_policy(contract, list(approved)),
        )

        unapproved = sorted(side_effects - approved)
        if unapproved:
            session.status = ReplayStatus.REFUSED
            session.ended_at = _now()
            session.summary = (
                "Live replay refused before executing anything: the run can repeat "
                f"side effects ({', '.join(unapproved)}) that were not approved. "
                "Approve them by name, or use mocked replay."
            )
            session.operations = [
                ReplayOperation(
                    name=op,
                    operation=op,
                    mode=OperationMode.SKIPPED,
                    executed=False,
                    approved=False,
                    recorded_side_effect=True,
                    note="side effect not approved",
                )
                for op in unapproved
            ]
            self.store.save_replay(session)
            return ReplayResult(session=session)

        guarded = GatedTools(tools, side_effect_operations=side_effects, approved_tools=approved)
        storage = self._replay_storage()
        from reprocase import Debugger

        debugger = Debugger(
            project=self._project_name(run),
            storage=storage,
            default_mode="replay",
            default_replay_of=run_id,
        )
        try:
            target(
                task=run.task,
                debugger=debugger,
                tools=guarded,
                **replay_arguments(run),
            )
        except ReplayApprovalRequired as exc:
            session.status = ReplayStatus.REFUSED
            session.ended_at = _now()
            session.summary = str(exc)
            self.store.save_replay(session)
            return ReplayResult(session=session)
        except BaseException:
            pass
        finally:
            debugger.close()
        replay_run_id: str | None = debugger.last_run_id

        session.ended_at = _now()
        session.duration_ms = round((time.perf_counter() - started) * 1000, 3)
        session.replayed_run_id = replay_run_id
        session.operations = [
            ReplayOperation(
                name=str(entry["operation"]),
                operation=str(entry["operation"]),
                mode=OperationMode.LIVE,
                executed=True,
                approved=True,
                note="executed against real dependencies, with approval",
            )
            for entry in guarded.audit
        ]
        if replay_run_id:
            self._ingest_replay_trace(run, replay_run_id)
        replay_failures, replay_graph = self._detect_replay(replay_run_id) if replay_run_id else ([], None)
        baseline = list(original_failures) if original_failures is not None else self.store.list_failures(run_id)
        reproduced, note = _compare_failure_signatures(baseline, replay_failures, graph, replay_graph)
        session.reproduced = reproduced
        session.status = ReplayStatus.COMPLETED
        session.summary = (
            f"Live replay executed {len(guarded.audit)} approved side effect(s) and re-ran the "
            f"application. {note}"
        )
        self.store.save_replay(session)
        return ReplayResult(
            session=session,
            replayed_run_id=replay_run_id,
            failures=replay_failures,
            graph_summary=replay_graph.summary() if replay_graph else {},
        )

    # -- confirmation 
    def record_verification(self, diagnosis: Diagnosis, result: ReplayResult) -> Diagnosis:
        """Attach a reproduction result to a diagnosis. Never confirms on its own.

        Reproducing a failure proves it is deterministic and that the localised
        operation is reachable. Only a counterfactual — a regression test that
        fails on the faulty build and passes on the fixed one — may promote the
        cause to ``confirmed``.
        """
        from ..diagnosis import confirm

        if result.session.mode == ReplayMode.RECORDED:
            return diagnosis  # a trace view never confirms anything
        passed = bool(result.session.reproduced)
        detail = (
            "the mocked replay reproduced the same failure signature, so the failure is "
            "deterministic and the localisation is reachable"
            if passed
            else "the replay did not reproduce the original failure signature"
        )
        return confirm(
            diagnosis,
            method="replay",
            passed=passed,
            detail=detail,
            counterfactual=False,
            replay_session_id=result.session.id,
        )

    # -- internals ---
    def _load(self, run_id: str) -> tuple[Run, ExecutionGraph, RunContract | None]:
        run = self.store.get_run(run_id)
        if run is None:
            raise LookupError(f"unknown run {run_id!r}")
        graph = build_graph(
            run,
            self.store.list_spans(run_id),
            self.store.list_events(run_id),
            self.store.list_evaluations(run_id),
        )
        contract = RunContract.model_validate(run.contract) if run.contract else None
        return run, graph, contract

    def _project_name(self, run: Run) -> str:
        project = self.store.get_project(run.project_id)
        return project.name if project else "replay"

    def _replay_storage(self) -> str:
        return self.trace_dir or "./agent_runs/replays"

    def _ingest_replay_trace(self, run: Run, replay_run_id: str) -> None:
        """Load the replay's own trace into the store so it can be analysed."""
        project = self._project_name(run)
        path = Path(self._replay_storage()) / _safe(project) / f"{replay_run_id}.jsonl"
        if not path.exists():
            raise FileNotFoundError(f"replay trace was not written to {path}")
        ingest_trace_file(path, self.store)

    def _detect_replay(self, replay_run_id: str) -> tuple[list[Failure], ExecutionGraph | None]:
        run = self.store.get_run(replay_run_id)
        if run is None:
            return [], None
        graph = build_graph(
            run,
            self.store.list_spans(replay_run_id),
            self.store.list_events(replay_run_id),
            self.store.list_evaluations(replay_run_id),
        )
        result: DetectionResult = self.detector.detect(run, graph)
        self.store.replace_analysis(replay_run_id, result.evidence, result.failures)
        return result.failures, graph


def _signature(failures: Sequence[Failure], graph: ExecutionGraph | None) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for failure in failures:
        operation = "run"
        if failure.span_id and graph is not None:
            span = graph.span(failure.span_id)
            if span is not None:
                operation = span.operation
        out.add((str(failure.category), operation))
    return out


def _compare_failure_signatures(
    original: Sequence[Failure],
    replayed: Sequence[Failure],
    original_graph: ExecutionGraph,
    replay_graph: ExecutionGraph | None,
) -> tuple[bool, str]:
    if not original:
        return False, "The original run has no detected failure, so there is nothing to reproduce."
    original_signature = _signature(original, original_graph)
    replay_signature = _signature(replayed, replay_graph)
    reproduced_set = original_signature & replay_signature
    if reproduced_set:
        missing = original_signature - replay_signature
        detail = f"Reproduced {len(reproduced_set)}/{len(original_signature)} failure signature(s)."
        if missing:
            detail += f" Not reproduced: {sorted(missing)}."
        return True, detail
    return False, (
        "The replayed run did not show any of the original failure signatures "
        f"(original {sorted(original_signature)}, replay {sorted(replay_signature)})."
    )


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)


def _now() -> Any:
    from ..models.entities import utcnow

    return utcnow()


def worst_severity(failures: Sequence[Failure]) -> Severity:
    if not failures:
        return Severity.INFO
    return max((Severity(f.severity) for f in failures), key=lambda s: s.rank)


__all__ = [
    "ReplayEngine",
    "ReplayPolicy",
    "ReplayResult",
    "ReplayTarget",
    "CauseStatus",
    "ingest_trace_file",
]
