"""PostgreSQL implementation of :class:`~.base.Store`.

Same protocol, same behaviour, different engine. The SQLite store stays the
default for local development (one file, no server); this one is for a shared
deployment where several people or services read the same runs.

Two things are deliberately different from the SQLite store, both improvements
that PostgreSQL makes cheap:

* **Real types.** ``timestamptz``, ``jsonb`` and ``boolean`` instead of text and
  integers, so the database can index and query the payload if it ever needs to.
* **Atomic analysis replacement.** ``replace_analysis`` deletes and re-inserts
  the derived records inside one transaction, so a crash mid-way cannot leave a
  run with half its failures and a stale diagnosis.

Duplicate SQL between the two stores is intentional. A dialect-generating
abstraction would be cleverer and worse: the two dialects differ in types,
upsert syntax and placeholder style, and a generator that hides that is harder
to review than 400 lines you can read. The conformance suite in
``tests/integration/test_store_conformance.py`` is what stops them drifting.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Sequence

from ..models import (
    Artifact,
    Diagnosis,
    Evaluation,
    Evidence,
    Failure,
    Project,
    RegressionTest,
    ReplaySession,
    Run,
    RunSummary,
    Span,
    SpanEvent,
)
from ..models.entities import utcnow
from .base import StoreError

try:  # pragma: no cover - import guard
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
    from psycopg_pool import ConnectionPool

    _PSYCOPG_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only without the extra
    _PSYCOPG_AVAILABLE = False
    psycopg = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]
    Jsonb = None  # type: ignore[assignment]
    ConnectionPool = None  # type: ignore[assignment]

INSTALL_HINT = 'pip install "reprocase[postgres]"'

_DDL = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    task TEXT,
    status TEXT,
    mode TEXT,
    started_at TIMESTAMPTZ,
    ended_at TIMESTAMPTZ,
    duration_ms DOUBLE PRECISION,
    replay_of TEXT,
    trace_file TEXT,
    agent_version TEXT,
    app_version TEXT,
    ingested_at TIMESTAMPTZ,
    payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_project ON runs(project_id, started_at DESC);
CREATE TABLE IF NOT EXISTS spans (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    parent_span_id TEXT,
    name TEXT,
    kind TEXT,
    status TEXT,
    started_at TIMESTAMPTZ,
    ended_at TIMESTAMPTZ,
    duration_ms DOUBLE PRECISION,
    seq INTEGER,
    tool_name TEXT,
    attempt INTEGER,
    retries INTEGER,
    side_effect BOOLEAN,
    payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_spans_run ON spans(run_id, seq);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    span_id TEXT,
    type TEXT,
    timestamp TIMESTAMPTZ,
    seq INTEGER,
    payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, seq);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    span_id TEXT,
    name TEXT,
    passed BOOLEAN,
    seq INTEGER,
    payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_eval_run ON evaluations(run_id, seq);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    span_id TEXT,
    kind TEXT,
    name TEXT,
    payload JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    span_id TEXT,
    kind TEXT,
    description TEXT,
    payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_run ON evidence(run_id);
CREATE TABLE IF NOT EXISTS failures (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    span_id TEXT,
    category TEXT,
    severity TEXT,
    certainty TEXT,
    detection_method TEXT,
    created_at TIMESTAMPTZ,
    payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_failures_run ON failures(run_id, created_at);
CREATE TABLE IF NOT EXISTS diagnoses (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    cause_status TEXT,
    confidence DOUBLE PRECISION,
    created_at TIMESTAMPTZ,
    payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_diagnoses_run ON diagnoses(run_id, created_at);
CREATE TABLE IF NOT EXISTS replay_sessions (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    mode TEXT,
    status TEXT,
    started_at TIMESTAMPTZ,
    reproduced BOOLEAN,
    payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_replay_run ON replay_sessions(run_id, started_at);
CREATE TABLE IF NOT EXISTS regression_tests (
    id TEXT PRIMARY KEY,
    failure_id TEXT,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    name TEXT,
    status TEXT,
    created_at TIMESTAMPTZ,
    payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tests_run ON regression_tests(run_id, created_at);
"""


def _json(model: Any) -> Any:
    return Jsonb(model.model_dump(mode="json"))


class PostgresStore:
    """PostgreSQL-backed store. Thread-safe: connections come from a pool."""

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 1,
        max_size: int = 10,
        init_schema: bool = True,
        timeout: float = 10.0,
    ) -> None:
        if not _PSYCOPG_AVAILABLE:  # pragma: no cover - import guard
            raise StoreError(
                f"the PostgreSQL store needs psycopg: {INSTALL_HINT}"
            )
        if not dsn:
            raise StoreError("PostgresStore needs a DSN, e.g. postgresql://user@host/db")
        self.dsn = dsn
        self._pool = ConnectionPool(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            open=True,
            # autocommit keeps single statements cheap; multi-statement blocks
            # open an explicit transaction with conn.transaction().
            kwargs={"autocommit": True, "row_factory": dict_row},
        )
        if init_schema:
            self._init_db()

    # -- connection ---
    @contextmanager
    def _conn(self) -> Iterator[Any]:
        with self._pool.connection() as conn:
            yield conn

    def _init_db(self) -> None:
        try:
            with self._conn() as conn:
                with conn.transaction():
                    conn.execute(_DDL)
        except Exception as err:  # pragma: no cover - server problems
            raise StoreError(f"cannot initialise the PostgreSQL schema: {err}") from err

    def close(self) -> None:
        self._pool.close()

    def __enter__(self) -> "PostgresStore":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.close()
        return False

    # -- projects -----
    def ensure_project(self, name: str) -> Project:
        existing = self.get_project_by_name(name)
        if existing is not None:
            return existing
        project = Project(id=f"proj_{abs(hash(name)) % 10**10:010d}", name=name)
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO projects (id, name, created_at, payload)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (name) DO NOTHING""",
                (project.id, project.name, project.created_at, _json(project)),
            )
        return self.get_project_by_name(name) or project

    def get_project(self, project_id: str) -> Project | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM projects WHERE id = %s", (project_id,)
            ).fetchone()
        return Project.model_validate(row["payload"]) if row else None

    def get_project_by_name(self, name: str) -> Project | None:
        with self._conn() as conn:
            row = conn.execute("SELECT payload FROM projects WHERE name = %s", (name,)).fetchone()
        return Project.model_validate(row["payload"]) if row else None

    def list_projects(self) -> list[Project]:
        with self._conn() as conn:
            rows = conn.execute("SELECT payload FROM projects ORDER BY name").fetchall()
        return [Project.model_validate(r["payload"]) for r in rows]

    # -- runs ---
    def save_run(self, run: Run) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO runs (id, project_id, task, status, mode, started_at, ended_at,
                        duration_ms, replay_of, trace_file, agent_version, app_version,
                        ingested_at, payload)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO UPDATE SET
                       status = EXCLUDED.status,
                       ended_at = EXCLUDED.ended_at,
                       duration_ms = EXCLUDED.duration_ms,
                       payload = EXCLUDED.payload""",
                (
                    run.id,
                    run.project_id,
                    run.task,
                    str(run.status),
                    str(run.mode),
                    run.started_at,
                    run.ended_at,
                    run.duration_ms,
                    run.replay_of,
                    run.trace_file,
                    run.agent_version,
                    run.app_version,
                    run.ingested_at,
                    _json(run),
                ),
            )

    def get_run(self, run_id: str) -> Run | None:
        with self._conn() as conn:
            row = conn.execute("SELECT payload FROM runs WHERE id = %s", (run_id,)).fetchone()
        return Run.model_validate(row["payload"]) if row else None

    def list_runs(self, project_id: str | None = None, limit: int = 100) -> list[RunSummary]:
        query = """
            SELECT r.payload AS payload,
                   (SELECT COUNT(*) FROM failures f WHERE f.run_id = r.id) AS failure_count
            FROM runs r
        """
        params: list[Any] = []
        if project_id:
            query += " WHERE r.project_id = %s"
            params.append(project_id)
        query += " ORDER BY r.started_at DESC LIMIT %s"
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        out: list[RunSummary] = []
        for row in rows:
            run = Run.model_validate(row["payload"])
            out.append(
                RunSummary(
                    id=run.id,
                    project_id=run.project_id,
                    task=run.task,
                    status=run.status,
                    mode=run.mode,
                    duration_ms=run.duration_ms,
                    started_at=run.started_at,
                    failure_count=int(row["failure_count"]),
                    replay_of=run.replay_of,
                )
            )
        return out

    def delete_run(self, run_id: str) -> None:
        """Children go with the run: every table has ON DELETE CASCADE."""
        with self._conn() as conn:
            conn.execute("DELETE FROM runs WHERE id = %s", (run_id,))

    # -- spans --
    def save_spans(self, spans: Sequence[Span]) -> None:
        if not spans:
            return
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO spans (id, run_id, parent_span_id, name, kind, status,
                            started_at, ended_at, duration_ms, seq, tool_name, attempt,
                            retries, side_effect, payload)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET
                           status = EXCLUDED.status, payload = EXCLUDED.payload""",
                    [
                        (
                            s.id,
                            s.run_id,
                            s.parent_span_id,
                            s.name,
                            str(s.kind),
                            str(s.status),
                            s.started_at,
                            s.ended_at,
                            s.duration_ms,
                            s.seq,
                            s.tool_name,
                            s.attempt,
                            s.retries,
                            bool(s.side_effect),
                            _json(s),
                        )
                        for s in spans
                    ],
                )

    def list_spans(self, run_id: str) -> list[Span]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM spans WHERE run_id = %s ORDER BY seq ASC", (run_id,)
            ).fetchall()
        return [Span.model_validate(r["payload"]) for r in rows]

    # -- events / evaluations / artifacts -----------------------------------
    def save_events(self, events: Sequence[SpanEvent]) -> None:
        if not events:
            return
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO events (id, run_id, span_id, type, timestamp, seq, payload)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload""",
                    [
                        (e.id, e.run_id, e.span_id, e.type, e.timestamp, e.seq, _json(e))
                        for e in events
                    ],
                )

    def list_events(self, run_id: str) -> list[SpanEvent]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM events WHERE run_id = %s ORDER BY seq ASC", (run_id,)
            ).fetchall()
        return [SpanEvent.model_validate(r["payload"]) for r in rows]

    def save_evaluations(self, evaluations: Sequence[Evaluation]) -> None:
        if not evaluations:
            return
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO evaluations (id, run_id, span_id, name, passed, seq, payload)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload""",
                    [
                        (e.id, e.run_id, e.span_id, e.name, bool(e.passed), e.seq, _json(e))
                        for e in evaluations
                    ],
                )

    def list_evaluations(self, run_id: str) -> list[Evaluation]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM evaluations WHERE run_id = %s ORDER BY seq ASC", (run_id,)
            ).fetchall()
        return [Evaluation.model_validate(r["payload"]) for r in rows]

    def save_artifacts(self, artifacts: Sequence[Artifact]) -> None:
        if not artifacts:
            return
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO artifacts (id, run_id, span_id, kind, name, payload)
                       VALUES (%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload""",
                    [
                        (a.id, a.run_id, a.span_id, a.kind, a.name, _json(a))
                        for a in artifacts
                    ],
                )

    def list_artifacts(self, run_id: str) -> list[Artifact]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM artifacts WHERE run_id = %s", (run_id,)
            ).fetchall()
        return [Artifact.model_validate(r["payload"]) for r in rows]

    # -- analysis -----
    def save_evidence(self, evidence: Sequence[Evidence]) -> None:
        if not evidence:
            return
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO evidence (id, run_id, span_id, kind, description, payload)
                       VALUES (%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload""",
                    [
                        (e.id, e.run_id, e.span_id, str(e.kind), e.description, _json(e))
                        for e in evidence
                    ],
                )

    def get_evidence(self, evidence_ids: Sequence[str]) -> list[Evidence]:
        if not evidence_ids:
            return []
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM evidence WHERE id = ANY(%s)", (list(evidence_ids),)
            ).fetchall()
        return [Evidence.model_validate(r["payload"]) for r in rows]

    def list_evidence(self, run_id: str) -> list[Evidence]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM evidence WHERE run_id = %s", (run_id,)
            ).fetchall()
        return [Evidence.model_validate(r["payload"]) for r in rows]

    def save_failures(self, failures: Sequence[Failure]) -> None:
        if not failures:
            return
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO failures (id, run_id, span_id, category, severity, certainty,
                            detection_method, created_at, payload)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload""",
                    [
                        (
                            f.id,
                            f.run_id,
                            f.span_id,
                            str(f.category),
                            str(f.severity),
                            str(f.certainty),
                            f.detection_method,
                            f.created_at,
                            _json(f),
                        )
                        for f in failures
                    ],
                )

    def list_failures(self, run_id: str) -> list[Failure]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM failures WHERE run_id = %s ORDER BY created_at ASC", (run_id,)
            ).fetchall()
        return [Failure.model_validate(r["payload"]) for r in rows]

    def get_failure(self, failure_id: str) -> Failure | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM failures WHERE id = %s", (failure_id,)
            ).fetchone()
        return Failure.model_validate(row["payload"]) if row else None

    def clear_analysis(self, run_id: str) -> None:
        with self._conn() as conn:
            with conn.transaction():
                conn.execute("DELETE FROM failures WHERE run_id = %s", (run_id,))
                conn.execute("DELETE FROM evidence WHERE run_id = %s", (run_id,))
                conn.execute("DELETE FROM diagnoses WHERE run_id = %s", (run_id,))

    def replace_analysis(
        self,
        run_id: str,
        evidence: Sequence[Evidence],
        failures: Sequence[Failure],
        diagnosis: Diagnosis | None = None,
    ) -> None:
        """Replace every derived record for a run in one transaction."""
        with self._conn() as conn:
            with conn.transaction():
                conn.execute("DELETE FROM failures WHERE run_id = %s", (run_id,))
                conn.execute("DELETE FROM evidence WHERE run_id = %s", (run_id,))
                conn.execute("DELETE FROM diagnoses WHERE run_id = %s", (run_id,))
                self._insert_evidence(conn, evidence)
                self._insert_failures(conn, failures)
                if diagnosis is not None:
                    self._insert_diagnosis(conn, diagnosis)

    def save_diagnosis(self, diagnosis: Diagnosis) -> None:
        with self._conn() as conn:
            self._insert_diagnosis(conn, diagnosis)

    def list_diagnoses(self, run_id: str) -> list[Diagnosis]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM diagnoses WHERE run_id = %s ORDER BY created_at ASC",
                (run_id,),
            ).fetchall()
        return [Diagnosis.model_validate(r["payload"]) for r in rows]

    def get_diagnosis(self, run_id: str) -> Diagnosis | None:
        diagnoses = self.list_diagnoses(run_id)
        return diagnoses[-1] if diagnoses else None

    # -- replay -
    def save_replay(self, session: ReplaySession) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO replay_sessions (id, run_id, mode, status, started_at,
                        reproduced, payload)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload""",
                (
                    session.id,
                    session.run_id,
                    str(session.mode),
                    str(session.status),
                    session.started_at,
                    None if session.reproduced is None else bool(session.reproduced),
                    _json(session),
                ),
            )

    def get_replay(self, session_id: str) -> ReplaySession | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM replay_sessions WHERE id = %s", (session_id,)
            ).fetchone()
        return ReplaySession.model_validate(row["payload"]) if row else None

    def list_replays(self, run_id: str | None = None, limit: int = 50) -> list[ReplaySession]:
        query = "SELECT payload FROM replay_sessions"
        params: list[Any] = []
        if run_id:
            query += " WHERE run_id = %s"
            params.append(run_id)
        query += " ORDER BY started_at DESC LIMIT %s"
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [ReplaySession.model_validate(r["payload"]) for r in rows]

    # -- regression tests ---------------------------------------------------
    def save_test(self, test: RegressionTest) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO regression_tests (id, failure_id, run_id, name, status,
                        created_at, payload)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO UPDATE SET
                       status = EXCLUDED.status, payload = EXCLUDED.payload""",
                (
                    test.id,
                    test.failure_id,
                    test.run_id,
                    test.name,
                    str(test.status),
                    test.created_at,
                    _json(test),
                ),
            )

    def get_test(self, test_id: str) -> RegressionTest | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM regression_tests WHERE id = %s", (test_id,)
            ).fetchone()
        return RegressionTest.model_validate(row["payload"]) if row else None

    def list_tests(self, run_id: str | None = None, limit: int = 100) -> list[RegressionTest]:
        query = "SELECT payload FROM regression_tests"
        params: list[Any] = []
        if run_id:
            query += " WHERE run_id = %s"
            params.append(run_id)
        query += " ORDER BY created_at DESC LIMIT %s"
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [RegressionTest.model_validate(r["payload"]) for r in rows]

    # -- internal insert helpers (shared by save_* and replace_analysis) ----
    def _insert_evidence(self, conn: Any, evidence: Sequence[Evidence]) -> None:
        if not evidence:
            return
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO evidence (id, run_id, span_id, kind, description, payload)
                   VALUES (%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload""",
                [
                    (e.id, e.run_id, e.span_id, str(e.kind), e.description, _json(e))
                    for e in evidence
                ],
            )

    def _insert_failures(self, conn: Any, failures: Sequence[Failure]) -> None:
        if not failures:
            return
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO failures (id, run_id, span_id, category, severity, certainty,
                        detection_method, created_at, payload)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload""",
                [
                    (
                        f.id,
                        f.run_id,
                        f.span_id,
                        str(f.category),
                        str(f.severity),
                        str(f.certainty),
                        f.detection_method,
                        f.created_at,
                        _json(f),
                    )
                    for f in failures
                ],
            )

    def _insert_diagnosis(self, conn: Any, diagnosis: Diagnosis) -> None:
        conn.execute(
            """INSERT INTO diagnoses (id, run_id, cause_status, confidence, created_at, payload)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload""",
            (
                diagnosis.id,
                diagnosis.run_id,
                str(diagnosis.cause_status),
                diagnosis.confidence,
                diagnosis.created_at,
                _json(diagnosis),
            ),
        )


__all__ = ["PostgresStore", "INSTALL_HINT", "utcnow"]
