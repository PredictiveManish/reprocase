"""Store conformance: one protocol, two engines, identical behaviour.

Every assertion here runs twice — once against SQLite, once against a real
PostgreSQL server. This is what stops the two implementations drifting; a
behaviour that only one of them has is a bug in the other.

The PostgreSQL leg is skipped when no server is available. Locally that is
satisfied by the ``pgserver`` package (an embedded PostgreSQL binary); in CI, by
setting ``REPROCASE_TEST_DSN``.
"""

from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone

import pytest

from reprocase_core.models import (
    Diagnosis,
    Evaluation,
    Evidence,
    Failure,
    FailureCategory,
    Certainty,
    Severity,
    Run,
    RunStatus,
    Span,
    SpanEvent,
    SpanKind,
    SpanStatus,
    TestStatus,
    ReplayMode,
    ReplaySession,
    ReplayStatus,
    RegressionTest,
    TestSpec,
)
from reprocase_core.storage import SqliteStore, open_store
from reprocase_core.storage.base import Store

T0 = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)


# ---------------
# backends
# ---------------
@pytest.fixture(scope="session")
def pg_dsn() -> str:
    dsn = os.environ.get("REPROCASE_TEST_DSN")
    if dsn:
        return dsn
    try:
        import psycopg  # noqa: F401
        import pgserver
    except ImportError:
        pytest.skip(
            "PostgreSQL not available: pip install psycopg[binary,pool] pgserver, "
            "or set REPROCASE_TEST_DSN"
        )
    directory = tempfile.mkdtemp(prefix="reprocase_pg_")
    server = pgserver.get_server(directory)
    return server.get_uri()


def _reset_schema(dsn: str) -> None:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")


@pytest.fixture(params=["sqlite", "postgres"])
def store(request, tmp_path, pg_dsn) -> Store:
    if request.param == "sqlite":
        yield SqliteStore(tmp_path / "conformance.db")
        return
    from reprocase_core.storage import PostgresStore

    _reset_schema(pg_dsn)
    backend = PostgresStore(pg_dsn)
    try:
        yield backend
    finally:
        backend.close()


# ---------------
# fixtures data
# ---------------
def make_run(store: Store, *, run_id: str = "run_c1", project: str = "conformance") -> Run:
    project_record = store.ensure_project(project)
    return Run(
        id=run_id,
        project_id=project_record.id,
        task="Process refund for transaction 103",
        status=RunStatus.OK,
        started_at=T0,
        ended_at=datetime(2026, 12, 20, 6, 0, 1, tzinfo=timezone.utc),
        duration_ms=1000.0,
        input={"task": "x", "scenario": "none"},
        output={"refunded": True},
        metadata={"agent": "refund-agent"},
        contract={"expected_tools": ["lookup_transaction"]},
        agent_version="refund-agent/1.0",
    )


def make_spans(run: Run) -> list[Span]:
    return [
        Span(
            id="sp_a",
            run_id=run.id,
            name="root",
            kind=SpanKind.AGENT,
            status=SpanStatus.OK,
            started_at=T0,
            duration_ms=900.0,
            seq=1,
        ),
        Span(
            id="sp_b",
            run_id=run.id,
            parent_span_id="sp_a",
            name="lookup_transaction",
            kind=SpanKind.TOOL,
            status=SpanStatus.OK,
            started_at=T0,
            duration_ms=12.5,
            seq=2,
            tool_name="lookup_transaction",
            tool_args={"transaction_id": "102"},
            tool_response={"transaction_id": "102", "amount": 1800},
            depends_on=["sp_a"],
            side_effect=False,
        ),
    ]


def make_failure(run: Run) -> Failure:
    return Failure(
        id="fail_c1",
        run_id=run.id,
        span_id="sp_b",
        category=FailureCategory.FAILED_ASSERTION,
        severity=Severity.HIGH,
        certainty=Certainty.INFERRED,
        detection_method="rule:failed_assertion.contract.tool_arg_equals/v1",
        title="lookup_transaction.transaction_id was '102', expected '103'",
        detail="x",
        evidence_ids=["evd_c1"],
    )


def make_evidence(run: Run) -> Evidence:
    return Evidence(
        id="evd_c1",
        run_id=run.id,
        kind="span_field",
        span_id="sp_b",
        locator="tool_args.transaction_id",
        description="the transaction id as actually passed",
        excerpt="102",
    )


def make_diagnosis(run: Run, failure: Failure) -> Diagnosis:
    return Diagnosis(
        id="diag_c1",
        run_id=run.id,
        symptom_failure_id=failure.id,
        symptom=failure.title,
        symptom_span_id="sp_b",
        cause_status="suspected",
        confidence=0.66,
        evidence_ids=["evd_c1"],
    )


# ---------------
# projects
# ---------------
def test_ensure_project_is_idempotent(store):
    first = store.ensure_project("alpha")
    second = store.ensure_project("alpha")
    assert first.id == second.id
    assert [p.name for p in store.list_projects()] == ["alpha"]


# ---------------
# runs
# ---------------
def test_run_round_trip(store):
    run = make_run(store)
    store.save_run(run)
    loaded = store.get_run(run.id)
    assert loaded is not None
    assert loaded.task == run.task
    assert loaded.input == run.input
    assert loaded.contract == run.contract
    assert loaded.status == RunStatus.OK
    assert loaded.agent_version == "refund-agent/1.0"


def test_unknown_run_is_none(store):
    assert store.get_run("run_missing") is None


def test_save_run_updates_in_place(store):
    run = make_run(store)
    store.save_run(run)
    run.status = RunStatus.ERROR
    run.duration_ms = 2500.0
    store.save_run(run)
    assert store.get_run(run.id).status == RunStatus.ERROR
    assert len(store.list_runs()) == 1


def test_list_runs_is_newest_first_with_failure_counts(store):
    older = make_run(store, run_id="run_old")
    older.started_at = datetime(2026, 12, 20, 5, 0, 0, tzinfo=timezone.utc)
    newer = make_run(store, run_id="run_new")
    newer.started_at = datetime(2026, 12, 20, 7, 0, 0, tzinfo=timezone.utc)
    store.save_run(older)
    store.save_run(newer)
    store.save_spans(make_spans(older))
    store.replace_analysis(older.id, [make_evidence(older)], [make_failure(older)], None)

    rows = store.list_runs()
    assert [r.id for r in rows] == ["run_new", "run_old"]
    assert rows[0].failure_count == 0
    assert rows[1].failure_count == 1


def test_list_runs_filters_by_project(store):
    run_a = make_run(store, run_id="run_a", project="alpha")
    run_b = make_run(store, run_id="run_b", project="beta")
    store.save_run(run_a)
    store.save_run(run_b)
    alpha = store.list_runs(run_a.project_id)
    assert [r.id for r in alpha] == ["run_a"]


# ---------------
# children
# ---------------
def test_spans_are_ordered_by_seq(store):
    run = make_run(store)
    store.save_run(run)
    spans = make_spans(run)
    store.save_spans(list(reversed(spans)))
    loaded = store.list_spans(run.id)
    assert [s.id for s in loaded] == ["sp_a", "sp_b"]
    assert loaded[1].tool_args == {"transaction_id": "102"}
    assert loaded[1].depends_on == ["sp_a"]


def test_events_evaluations_artifacts_round_trip(store):
    run = make_run(store)
    store.save_run(run)
    store.save_events(
        [SpanEvent(id="ev_1", run_id=run.id, span_id="sp_b", type="checkpoint", timestamp=T0, seq=3)]
    )
    store.save_evaluations(
        [Evaluation(id="val_1", run_id=run.id, span_id="sp_b", name="amount_ok", passed=False, seq=4)]
    )
    assert store.list_events(run.id)[0].type == "checkpoint"
    evaluations = store.list_evaluations(run.id)
    assert evaluations[0].passed is False, "a boolean must survive the round trip as a boolean"


def test_delete_run_removes_children(store):
    run = make_run(store)
    store.save_run(run)
    store.save_spans(make_spans(run))
    store.replace_analysis(run.id, [make_evidence(run)], [make_failure(run)], None)
    store.delete_run(run.id)
    assert store.get_run(run.id) is None
    assert store.list_spans(run.id) == []
    assert store.list_failures(run.id) == []
    assert store.list_evidence(run.id) == []


# ---------------
# analysis
# ---------------
def test_failures_and_evidence_by_id(store):
    run = make_run(store)
    store.save_run(run)
    evidence = make_evidence(run)
    failure = make_failure(run)
    store.replace_analysis(run.id, [evidence], [failure], None)

    assert store.get_failure(failure.id).title == failure.title
    assert store.get_failure("fail_missing") is None
    fetched = store.get_evidence([evidence.id])
    assert len(fetched) == 1 and fetched[0].locator == "tool_args.transaction_id"
    assert store.get_evidence([]) == []


def test_replace_analysis_is_idempotent_and_replaces(store):
    """Re-analysing a run must not accumulate duplicates or leave stale records."""
    run = make_run(store)
    store.save_run(run)
    evidence = make_evidence(run)
    failure = make_failure(run)
    diagnosis = make_diagnosis(run, failure)

    for _ in range(3):
        store.replace_analysis(run.id, [evidence], [failure], diagnosis)

    assert len(store.list_failures(run.id)) == 1
    assert len(store.list_evidence(run.id)) == 1
    assert len(store.list_diagnoses(run.id)) == 1
    assert store.get_diagnosis(run.id).cause_status == "suspected"


def test_replace_analysis_drops_records_that_no_longer_apply(store):
    run = make_run(store)
    store.save_run(run)
    store.replace_analysis(run.id, [make_evidence(run)], [make_failure(run)], None)
    store.replace_analysis(run.id, [], [], None)
    assert store.list_failures(run.id) == []
    assert store.list_evidence(run.id) == []
    assert store.get_diagnosis(run.id) is None


def test_latest_diagnosis_wins(store):
    run = make_run(store)
    store.save_run(run)
    failure = make_failure(run)
    first = make_diagnosis(run, failure)
    # Pin both timestamps. Relying on ``created_at`` defaulting to "now" made
    # this test pass only while the hard-coded value was still in the future.
    first.created_at = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)
    second = make_diagnosis(run, failure)
    second.id = "diag_c2"
    second.created_at = datetime(2026, 12, 20, 7, 0, 0, tzinfo=timezone.utc)
    second.cause_status = "confirmed"
    store.save_diagnosis(first)
    store.save_diagnosis(second)
    assert store.get_diagnosis(run.id).id == "diag_c2"
    assert len(store.list_diagnoses(run.id)) == 2


# ---------------
# replay and regression
# ---------------
def test_replay_sessions_round_trip(store):
    run = make_run(store)
    store.save_run(run)
    session = ReplaySession(
        id="replay_1",
        run_id=run.id,
        mode=ReplayMode.MOCKED,
        status=ReplayStatus.COMPLETED,
        reproduced=True,
        is_reproduction=True,
    )
    store.save_replay(session)
    loaded = store.get_replay("replay_1")
    assert loaded.reproduced is True
    assert loaded.mode == ReplayMode.MOCKED
    assert len(store.list_replays(run.id)) == 1


def test_replay_with_unknown_reproduction_is_not_false(store):
    """``reproduced=None`` means "we do not know" and must not become False."""
    run = make_run(store)
    store.save_run(run)
    store.save_replay(
        ReplaySession(id="replay_2", run_id=run.id, mode=ReplayMode.RECORDED, reproduced=None)
    )
    assert store.get_replay("replay_2").reproduced is None


def test_regression_tests_round_trip_and_update(store):
    run = make_run(store)
    store.save_run(run)
    test = RegressionTest(
        id="test_1",
        failure_id="fail_c1",
        run_id=run.id,
        name="test_lookup_transaction",
        status=TestStatus.DRAFT,
        code="def test_x():\n    pass\n",
        spec=TestSpec(
            name="test_lookup_transaction",
            agent_module="m",
            agent_entry="f",
            task="t",
        ),
    )
    store.save_test(test)
    loaded = store.get_test("test_1")
    assert loaded.status == TestStatus.DRAFT
    assert loaded.spec.name == "test_lookup_transaction"

    loaded.status = TestStatus.APPROVED
    store.save_test(loaded)
    assert store.get_test("test_1").status == TestStatus.APPROVED
    assert len(store.list_tests(run.id)) == 1


# ---------------
# the same trace must produce the same analysis on both engines
# ---------------
def test_identical_analysis_from_identical_trace(store, capture, tmp_path):
    from reprocase_core.pipeline import AnalysisPipeline
    from reprocase_core.storage import ingest_trace_file

    traces = capture("wrong_transaction")
    trace_file = next(traces.rglob("*.jsonl"))

    ingested = ingest_trace_file(trace_file, store)
    bundle = AnalysisPipeline(store).analyze_run(ingested.run_id)

    assert bundle.run.status == RunStatus.OK
    assert [str(f.category) for f in bundle.failures] == ["failed_assertion"]
    assert bundle.failures[0].span_id is not None
    assert bundle.diagnosis.primary_cause.operation == "lookup_transaction"
    assert bundle.diagnosis.cause_status == "suspected"
    assert bundle.diagnosis.evidence_ids

    # The analysis survives a reload from the store, not just the in-memory copy.
    assert len(store.list_failures(ingested.run_id)) == len(bundle.failures)
    assert store.get_diagnosis(ingested.run_id).primary_cause.operation == "lookup_transaction"
    assert len(store.list_spans(ingested.run_id)) == len(bundle.graph.flat)


# ---------------
# the DSN factory
# ---------------
def test_open_store_picks_the_engine(tmp_path, pg_dsn):
    sqlite = open_store(str(tmp_path / "x.db"))
    assert isinstance(sqlite, SqliteStore)

    from reprocase_core.storage import PostgresStore

    postgres = open_store(pg_dsn)
    assert isinstance(postgres, PostgresStore)
    postgres.close()
