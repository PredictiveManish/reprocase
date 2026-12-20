"""FastAPI application.

Read endpoints are pure queries over the store. The three state-changing
endpoints are all explicit and reversible: ingest, analyse, and replay. Replay
never touches the original trace; it writes a new run.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse

from reprocase_core.detection import DetectionConfig, Detector
from reprocase_core.diagnosis import DiagnosisConfig, DiagnosisEngine
from reprocase_core.models import (
    CauseStatus,
    RunContract,
    RegressionTest,
    ReplayMode,
    TestStatus,
)
from reprocase_core.pipeline import AnalysisPipeline
from reprocase_core.regression import (
    GenerationConfig,
    RegressionGenerator,
    TestNotApproved,
    materialize,
    run_test,
    select_failure,
)
from reprocase_core.replay import ReplayEngine, ReplayPolicy
from reprocase_core.storage import (
    SqliteStore,
    Store,
    ingest_directory,
    ingest_trace_file,
    open_store,
)

from .schemas import (
    AnalysisOut,
    ApproveRequest,
    IngestOut,
    IngestRequest,
    ProjectOut,
    RegressionOut,
    ReplayOut,
    ReplayRequest,
    RunDetailOut,
    RunListOut,
    RunTestRequest,
    SpanNodeOut,
    TargetOut,
)
from .targets import TargetRegistry, load_from_env

DASHBOARD_DIR = Path(__file__).parent / "dashboard"


def _span_tree(nodes: list[Any]) -> list[SpanNodeOut]:
    return [
        SpanNodeOut(
            span=node.span,
            depth=node.depth,
            orphan=node.orphan,
            children=_span_tree(node.children),
        )
        for node in nodes
    ]


def create_app(
    store: Store | None = None,
    *,
    targets: TargetRegistry | None = None,
    trace_root: str | None = None,
    regression_dir: str | None = None,
    replay_dir: str | None = None,
    pythonpath: list[str] | None = None,
) -> FastAPI:
    # REPROCASE_DB accepts a SQLite path or a postgresql:// DSN.
    db_path = os.environ.get("REPROCASE_DB", "./reprocase.db")
    store = store or open_store(db_path)
    registry = targets or load_from_env()
    trace_root = trace_root or os.environ.get("REPROCASE_TRACES", "./agent_runs")
    regression_dir = regression_dir or os.environ.get(
        "REPROCASE_REGRESSION_DIR", "./generated_tests"
    )
    replay_dir = replay_dir or os.environ.get("REPROCASE_REPLAY_DIR", "./agent_runs/replays")
    pythonpath = pythonpath or [p for p in os.environ.get("REPROCASE_PYTHONPATH", "").split(os.pathsep) if p]

    pipeline = AnalysisPipeline(store, detector=Detector(DetectionConfig()), diagnostician=DiagnosisEngine(DiagnosisConfig()))
    replayer = ReplayEngine(store, detector=Detector(DetectionConfig()), policy=ReplayPolicy(), trace_dir=replay_dir)

    app = FastAPI(
        title="Reprocase",
        version="0.2.0",
        description=(
            "Investigate, reproduce and regression-test failures in AI agent executions.\n\n"
            "Pipeline: capture -> reconstruct -> detect -> diagnose -> replay -> regression test."
        ),
    )
    app.state.store = store
    app.state.pipeline = pipeline
    app.state.replayer = replayer
    app.state.targets = registry

    # -- meta ---
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": app.version, "targets": [t.project for t in registry.all()]}

    @app.get("/api/targets", response_model=list[TargetOut])
    def list_targets() -> list[TargetOut]:
        return [
            TargetOut(
                project=t.project,
                agent_module=t.agent_module,
                agent_entry=t.agent_entry,
                tools_factory=t.tools_factory,
            )
            for t in registry.all()
        ]

    # -- projects -----
    @app.get("/api/projects", response_model=list[ProjectOut])
    def list_projects() -> list[ProjectOut]:
        out: list[ProjectOut] = []
        for project in store.list_projects():
            runs = store.list_runs(project.id, limit=1000)
            out.append(
                ProjectOut(
                    id=project.id,
                    name=project.name,
                    run_count=len(runs),
                    failure_count=sum(r.failure_count for r in runs),
                )
            )
        return out

    # -- ingest -
    @app.post("/api/ingest", response_model=IngestOut)
    def ingest(request: IngestRequest) -> IngestOut:
        path = Path(request.path)
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"path not found: {path}")
        if path.is_dir():
            report = ingest_directory(path, store, replace=request.replace)
            run_ids = report.run_ids
            ingested = [r.model_dump(mode="json") for r in report.results]
            errors = report.errors
        else:
            result = ingest_trace_file(path, store, replace=request.replace)
            run_ids = [] if result.skipped else [result.run_id]
            ingested = [result.model_dump(mode="json")]
            errors = []
        analyzed = []
        for run_id in run_ids:
            pipeline.analyze_run(run_id)
            analyzed.append(run_id)
        return IngestOut(ingested=ingested, errors=errors, analyzed=analyzed)

    # -- runs ---
    @app.get("/api/runs", response_model=RunListOut)
    def list_runs(
        project_id: str | None = None,
        limit: int = Query(default=100, le=1000),
    ) -> RunListOut:
        return RunListOut(runs=store.list_runs(project_id, limit=limit))

    @app.get("/api/runs/{run_id}", response_model=RunDetailOut)
    def get_run(run_id: str) -> RunDetailOut:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"unknown run {run_id}")
        _, graph = pipeline.load(run_id)
        project = store.get_project(run.project_id)
        diagnosis = store.get_diagnosis(run_id)
        return RunDetailOut(
            run=run,
            project=project.name if project else None,
            tree=_span_tree(graph.roots),
            failures=store.list_failures(run_id),
            diagnosis=diagnosis,
            evidence=store.list_evidence(run_id),
            tool_sequence=graph.tool_sequence(),
            graph_warnings=graph.warnings,
            replays=store.list_replays(run_id),
            tests=store.list_tests(run_id),
        )

    @app.post("/api/runs/{run_id}/analyze", response_model=AnalysisOut)
    def analyze(run_id: str) -> AnalysisOut:
        if store.get_run(run_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown run {run_id}")
        bundle = pipeline.analyze_run(run_id)
        return AnalysisOut(
            run_id=run_id,
            failure_count=len(bundle.failures),
            failures=bundle.failures,
            diagnosis=bundle.diagnosis,
            evidence=bundle.evidence,
            notes=bundle.notes,
            duration_ms=bundle.duration_ms,
        )

    @app.get("/api/runs/{run_id}/diagnosis")
    def get_diagnosis(run_id: str) -> JSONResponse:
        diagnosis = store.get_diagnosis(run_id)
        if diagnosis is None:
            raise HTTPException(status_code=404, detail="no diagnosis yet; POST /analyze first")
        return JSONResponse(diagnosis.model_dump(mode="json"))

    # -- replay -
    @app.post("/api/runs/{run_id}/replay", response_model=ReplayOut)
    def replay(run_id: str, request: ReplayRequest) -> ReplayOut:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"unknown run {run_id}")
        mode = ReplayMode(request.mode)
        if mode == ReplayMode.RECORDED:
            result = replayer.recorded_replay(run_id)
            return ReplayOut(
                session=result.session,
                replayed_run_id=None,
                reproduced=None,
                is_reproduction=False,
                graph_summary=result.graph_summary,
            )

        project = store.get_project(run.project_id)
        target = registry.get(project.name if project else "")
        if target is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"no replay target registered for project {project.name if project else '?'}. "
                    "Register one in REPROCASE_TARGETS; the server never imports a module "
                    "named in a request."
                ),
            )
        entry, factory = target.resolve()
        failures = store.list_failures(run_id)

        if mode == ReplayMode.MOCKED:
            result = replayer.mocked_replay(run_id, entry, original_failures=failures)
        else:
            tools = factory("none") if factory else None
            if tools is None:
                raise HTTPException(
                    status_code=409,
                    detail="live replay needs a tools factory registered for this project",
                )
            result = replayer.live_replay(
                run_id,
                entry,
                tools=tools,
                approved_tools=request.approved_tools,
                original_failures=failures,
            )

        diagnosis = store.get_diagnosis(run_id)
        if diagnosis is not None and result.session.is_reproduction:
            diagnosis = replayer.record_verification(diagnosis, result)
            store.save_diagnosis(diagnosis)

        return ReplayOut(
            session=result.session,
            replayed_run_id=result.replayed_run_id,
            reproduced=result.session.reproduced,
            is_reproduction=result.session.is_reproduction,
            failures=result.failures,
            graph_summary=result.graph_summary,
            diagnosis=diagnosis,
        )

    @app.get("/api/replays/{session_id}")
    def get_replay(session_id: str) -> JSONResponse:
        session = store.get_replay(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"unknown replay {session_id}")
        return JSONResponse(session.model_dump(mode="json"))

    # -- regression ---
    @app.post("/api/failures/{failure_id}/regression", response_model=RegressionOut)
    def generate_regression(failure_id: str) -> RegressionOut:
        failure = store.get_failure(failure_id)
        if failure is None:
            raise HTTPException(status_code=404, detail=f"unknown failure {failure_id}")
        run = store.get_run(failure.run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"unknown run {failure.run_id}")
        project = store.get_project(run.project_id)
        target = registry.get(project.name if project else "")
        if target is None:
            raise HTTPException(
                status_code=409,
                detail="register a target for this project so the test knows what to import",
            )
        _, graph = pipeline.load(failure.run_id)
        generator = RegressionGenerator(
            GenerationConfig(
                agent_module=target.agent_module,
                agent_entry=target.agent_entry,
                tools_factory=target.tools_factory,
            )
        )
        diagnosis = store.get_diagnosis(failure.run_id)
        chosen = failure
        siblings = store.list_failures(failure.run_id)
        contract = RunContract.model_validate(run.contract) if run.contract else None
        better = select_failure(siblings, contract)
        if better is not None and better.id != failure.id:
            from reprocase_core.regression import assertion_specificity

            if assertion_specificity(better, contract) > assertion_specificity(failure, contract):
                # The requested failure only supports a "did not crash" test.
                # Encode the most specific sibling instead and record why.
                chosen = better
        test = generator.generate(chosen, run, graph, diagnosis)
        test.origin["requested_failure_id"] = failure.id
        if chosen.id != failure.id:
            test.origin["selection_note"] = (
                "the requested failure only supports a generic assertion; generated from the "
                "most specific failure on the same run instead"
            )
        store.save_test(test)
        return RegressionOut(test=test)

    @app.get("/api/regression", response_model=list[RegressionTest])
    def list_regression(run_id: str | None = None, limit: int = Query(default=100, le=500)):
        return store.list_tests(run_id, limit=limit)

    @app.get("/api/regression/{test_id}", response_model=RegressionOut)
    def get_regression(test_id: str) -> RegressionOut:
        test = store.get_test(test_id)
        if test is None:
            raise HTTPException(status_code=404, detail=f"unknown test {test_id}")
        return RegressionOut(test=test)

    @app.post("/api/regression/{test_id}/approve", response_model=RegressionOut)
    def approve(test_id: str, request: ApproveRequest) -> RegressionOut:
        test = store.get_test(test_id)
        if test is None:
            raise HTTPException(status_code=404, detail=f"unknown test {test_id}")
        from reprocase_core.models import utcnow

        test.status = TestStatus.APPROVED
        test.approved_at = utcnow()
        test.approved_by = request.approved_by
        store.save_test(test)
        return RegressionOut(test=test)

    @app.post("/api/regression/{test_id}/run", response_model=RegressionOut)
    def execute(test_id: str, request: RunTestRequest) -> RegressionOut:
        test = store.get_test(test_id)
        if test is None:
            raise HTTPException(status_code=404, detail=f"unknown test {test_id}")
        try:
            result = run_test(
                test,
                directory=regression_dir,
                pythonpath=pythonpath or None,
                agent_variant=request.agent_variant,
            )
        except TestNotApproved as err:
            raise HTTPException(status_code=409, detail=str(err)) from err
        test.last_result = result
        test.results.append(result)
        store.save_test(test)
        return RegressionOut(test=test)

    @app.post("/api/regression/{test_id}/verify", response_model=RegressionOut)
    def verify_fix(test_id: str, request: RunTestRequest) -> RegressionOut:
        """Run the test against the faulty and the fixed build.

        A test that passes on both proves nothing. A test that fails on the
        faulty build and passes on the fixed one is the counterfactual that
        confirms the diagnosis and shows the fix prevents recurrence.
        """
        test = store.get_test(test_id)
        if test is None:
            raise HTTPException(status_code=404, detail=f"unknown test {test_id}")
        try:
            buggy = run_test(test, directory=regression_dir, pythonpath=pythonpath or None, agent_variant="v1")
            fixed = run_test(test, directory=regression_dir, pythonpath=pythonpath or None, agent_variant="v2")
        except TestNotApproved as err:
            raise HTTPException(status_code=409, detail=str(err)) from err

        buggy.note = "faulty build"
        fixed.note = "fixed build"
        test.last_result = fixed
        test.results.extend([buggy, fixed])
        store.save_test(test)

        diagnosis = store.get_diagnosis(test.run_id)
        if diagnosis is not None and diagnosis.primary_cause is not None:
            from reprocase_core.diagnosis import confirm

            passed = (not buggy.passed) and fixed.passed
            confirm(
                diagnosis,
                method="regression_test",
                passed=passed,
                counterfactual=True,
                detail=(
                    f"test {test.name} fails on the faulty build and passes on the fixed build"
                    if passed
                    else f"test {test.name} did not separate the two builds "
                    f"(faulty passed={buggy.passed}, fixed passed={fixed.passed})"
                ),
                regression_test_id=test.id,
            )
            store.save_diagnosis(diagnosis)
        return RegressionOut(test=test)

    @app.get("/api/regression/{test_id}/file")
    def download(test_id: str) -> JSONResponse:
        test = store.get_test(test_id)
        if test is None:
            raise HTTPException(status_code=404, detail=f"unknown test {test_id}")
        path = materialize(test, regression_dir)
        return JSONResponse({"path": str(path), "code": test.code})

    # -- dashboard ----
    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        index = DASHBOARD_DIR / "index.html"
        if not index.exists():  # pragma: no cover - packaging problem
            raise HTTPException(status_code=500, detail="dashboard assets missing")
        return HTMLResponse(index.read_text(encoding="utf-8"))

    return app


def summary_line(diagnosis: Any) -> str:
    if diagnosis is None:
        return "no diagnosis"
    status = str(diagnosis.cause_status)
    if str(diagnosis.cause_status) == str(CauseStatus.CONFIRMED):
        return f"confirmed cause: {diagnosis.primary_cause.operation if diagnosis.primary_cause else '?'}"
    return f"{status} cause: {diagnosis.primary_cause.operation if diagnosis.primary_cause else 'unknown'}"


__all__ = ["create_app", "summary_line"]
