"""SQLite implementation of :class:`~.base.Store`.

Layout: one table per entity. Columns are the fields the product actually
filters, sorts or joins on (``run_id``, ``status``, ``category``, timestamps);
the authoritative record is the JSON payload, which is what round-trips. This
keeps schema evolution honest — a new optional field never needs a migration —
without giving up indexed queries. See ``docs/data-model.md``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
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

_DDL = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    task TEXT,
    status TEXT,
    mode TEXT,
    started_at TEXT,
    ended_at TEXT,
    duration_ms REAL,
    replay_of TEXT,
    trace_file TEXT,
    agent_version TEXT,
    app_version TEXT,
    ingested_at TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_project ON runs(project_id, started_at DESC);
CREATE TABLE IF NOT EXISTS spans (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    parent_span_id TEXT,
    name TEXT,
    kind TEXT,
    status TEXT,
    started_at TEXT,
    ended_at TEXT,
    duration_ms REAL,
    seq INTEGER,
    tool_name TEXT,
    attempt INTEGER,
    retries INTEGER,
    side_effect INTEGER,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_spans_run ON spans(run_id, seq);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    span_id TEXT,
    type TEXT,
    timestamp TEXT,
    seq INTEGER,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, seq);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    span_id TEXT,
    name TEXT,
    passed INTEGER,
    seq INTEGER,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_eval_run ON evaluations(run_id, seq);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    span_id TEXT,
    kind TEXT,
    name TEXT,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    span_id TEXT,
    kind TEXT,
    description TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_run ON evidence(run_id);
CREATE TABLE IF NOT EXISTS failures (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    span_id TEXT,
    category TEXT,
    severity TEXT,
    certainty TEXT,
    detection_method TEXT,
    created_at TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_failures_run ON failures(run_id, created_at);
CREATE TABLE IF NOT EXISTS diagnoses (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    cause_status TEXT,
    confidence REAL,
    created_at TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_diagnoses_run ON diagnoses(run_id, created_at);
CREATE TABLE IF NOT EXISTS replay_sessions (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    mode TEXT,
    status TEXT,
    started_at TEXT,
    reproduced INTEGER,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_replay_run ON replay_sessions(run_id, started_at);
CREATE TABLE IF NOT EXISTS regression_tests (
    id TEXT PRIMARY KEY,
    failure_id TEXT,
    run_id TEXT NOT NULL,
    name TEXT,
    status TEXT,
    created_at TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tests_run ON regression_tests(run_id, created_at);
"""


def _dump(model: Any) -> str:
    return json.dumps(model.model_dump(mode="json"), ensure_ascii=False)


class SqliteStore:
    """SQLite-backed store. Thread-safe: one connection per operation."""

    def __init__(self, path: str | Path = "./reprocase.db", *, timeout: float = 10.0) -> None:
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._timeout = timeout
        self._lock = threading.Lock()
        self._memory_conn: sqlite3.Connection | None = None
        self._init_db()

    # -- connection ---
    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        if str(self.path) == ":memory:":
            if self._memory_conn is None:
                self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._memory_conn.row_factory = sqlite3.Row
                self._memory_conn.executescript(_DDL)
            conn = self._memory_conn
            with self._lock:
                yield conn
                conn.commit()
            return
        conn = sqlite3.connect(str(self.path), timeout=self._timeout)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        try:
            with self._conn() as conn:
                conn.executescript(_DDL)
                if str(self.path) != ":memory:":
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA foreign_keys=ON")
        except sqlite3.Error as err:  # pragma: no cover - disk problems
            raise StoreError(f"cannot initialise store at {self.path}: {err}") from err

    # -- projects -----
    def ensure_project(self, name: str) -> Project:
        existing = self.get_project_by_name(name)
        if existing is not None:
            return existing
        project = Project(id=f"proj_{abs(hash(name)) % 10**10:010d}", name=name)
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO projects (id, name, created_at, payload) VALUES (?,?,?,?)",
                (project.id, project.name, project.created_at.isoformat(), _dump(project)),
            )
        found = self.get_project_by_name(name)
        return found or project

    def get_project(self, project_id: str) -> Project | None:
        with self._conn() as conn:
            row = conn.execute("SELECT payload FROM projects WHERE id=?", (project_id,)).fetchone()
        return Project.model_validate_json(row["payload"]) if row else None

    def get_project_by_name(self, name: str) -> Project | None:
        with self._conn() as conn:
            row = conn.execute("SELECT payload FROM projects WHERE name=?", (name,)).fetchone()
        return Project.model_validate_json(row["payload"]) if row else None

    def list_projects(self) -> list[Project]:
        with self._conn() as conn:
            rows = conn.execute("SELECT payload FROM projects ORDER BY name").fetchall()
        return [Project.model_validate_json(r["payload"]) for r in rows]

    # -- runs ---
    def save_run(self, run: Run) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO runs (id, project_id, task, status, mode, started_at, ended_at,
                       duration_ms, replay_of, trace_file, agent_version, app_version,
                       ingested_at, payload)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                       status=excluded.status, ended_at=excluded.ended_at,
                       duration_ms=excluded.duration_ms, payload=excluded.payload""",
                (
                    run.id,
                    run.project_id,
                    run.task,
                    str(run.status),
                    str(run.mode),
                    run.started_at.isoformat(),
                    run.ended_at.isoformat() if run.ended_at else None,
                    run.duration_ms,
                    run.replay_of,
                    run.trace_file,
                    run.agent_version,
                    run.app_version,
                    run.ingested_at.isoformat(),
                    _dump(run),
                ),
            )

    def get_run(self, run_id: str) -> Run | None:
        with self._conn() as conn:
            row = conn.execute("SELECT payload FROM runs WHERE id=?", (run_id,)).fetchone()
        return Run.model_validate_json(row["payload"]) if row else None

    def list_runs(self, project_id: str | None = None, limit: int = 100) -> list[RunSummary]:
        query = """
            SELECT r.payload AS payload,
                   (SELECT COUNT(*) FROM failures f WHERE f.run_id = r.id) AS failure_count
            FROM runs r
        """
        params: list[Any] = []
        if project_id:
            query += " WHERE r.project_id = ?"
            params.append(project_id)
        query += " ORDER BY r.started_at DESC LIMIT ?"
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        out: list[RunSummary] = []
        for row in rows:
            run = Run.model_validate_json(row["payload"])
            out.append(
                RunSummary(
                    id=run.id,
                    project_id=run.project_id,
                    task=run.task,
                    status=run.status,
                    mode=run.mode,
                    duration_ms=run.duration_ms,
                    started_at=run.started_at,
                    failure_count=row["failure_count"],
                    replay_of=run.replay_of,
                )
            )
        return out

    def delete_run(self, run_id: str) -> None:
        with self._conn() as conn:
            for table in (
                "spans",
                "events",
                "evaluations",
                "artifacts",
                "evidence",
                "failures",
                "diagnoses",
                "replay_sessions",
                "regression_tests",
            ):
                conn.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
            conn.execute("DELETE FROM runs WHERE id=?", (run_id,))

    # -- spans --
    def save_spans(self, spans: Sequence[Span]) -> None:
        with self._conn() as conn:
            conn.executemany(
                """INSERT INTO spans (id, run_id, parent_span_id, name, kind, status, started_at,
                        ended_at, duration_ms, seq, tool_name, attempt, retries, side_effect, payload)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, status=excluded.status""",
                [
                    (
                        s.id,
                        s.run_id,
                        s.parent_span_id,
                        s.name,
                        str(s.kind),
                        str(s.status),
                        s.started_at.isoformat(),
                        s.ended_at.isoformat() if s.ended_at else None,
                        s.duration_ms,
                        s.seq,
                        s.tool_name,
                        s.attempt,
                        s.retries,
                        int(s.side_effect),
                        _dump(s),
                    )
                    for s in spans
                ],
            )

    def list_spans(self, run_id: str) -> list[Span]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM spans WHERE run_id=? ORDER BY seq ASC", (run_id,)
            ).fetchall()
        return [Span.model_validate_json(r["payload"]) for r in rows]

    # -- events / evaluations / artifacts -----------------------------------
    def save_events(self, events: Sequence[SpanEvent]) -> None:
        if not events:
            return
        with self._conn() as conn:
            conn.executemany(
                """INSERT OR REPLACE INTO events (id, run_id, span_id, type, timestamp, seq, payload)
                   VALUES (?,?,?,?,?,?,?)""",
                [
                    (
                        e.id,
                        e.run_id,
                        e.span_id,
                        e.type,
                        e.timestamp.isoformat(),
                        e.seq,
                        _dump(e),
                    )
                    for e in events
                ],
            )

    def list_events(self, run_id: str) -> list[SpanEvent]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM events WHERE run_id=? ORDER BY seq ASC", (run_id,)
            ).fetchall()
        return [SpanEvent.model_validate_json(r["payload"]) for r in rows]

    def save_evaluations(self, evaluations: Sequence[Evaluation]) -> None:
        if not evaluations:
            return
        with self._conn() as conn:
            conn.executemany(
                """INSERT OR REPLACE INTO evaluations (id, run_id, span_id, name, passed, seq, payload)
                   VALUES (?,?,?,?,?,?,?)""",
                [
                    (e.id, e.run_id, e.span_id, e.name, int(e.passed), e.seq, _dump(e))
                    for e in evaluations
                ],
            )

    def list_evaluations(self, run_id: str) -> list[Evaluation]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM evaluations WHERE run_id=? ORDER BY seq ASC", (run_id,)
            ).fetchall()
        return [Evaluation.model_validate_json(r["payload"]) for r in rows]

    def save_artifacts(self, artifacts: Sequence[Artifact]) -> None:
        if not artifacts:
            return
        with self._conn() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO artifacts (id, run_id, span_id, kind, name, payload) VALUES (?,?,?,?,?,?)",
                [(a.id, a.run_id, a.span_id, a.kind, a.name, _dump(a)) for a in artifacts],
            )

    def list_artifacts(self, run_id: str) -> list[Artifact]:
        with self._conn() as conn:
            rows = conn.execute("SELECT payload FROM artifacts WHERE run_id=?", (run_id,)).fetchall()
        return [Artifact.model_validate_json(r["payload"]) for r in rows]

    # -- analysis -----
    def save_evidence(self, evidence: Sequence[Evidence]) -> None:
        if not evidence:
            return
        with self._conn() as conn:
            conn.executemany(
                """INSERT OR REPLACE INTO evidence (id, run_id, span_id, kind, description, payload)
                   VALUES (?,?,?,?,?,?)""",
                [
                    (e.id, e.run_id, e.span_id, str(e.kind), e.description, _dump(e))
                    for e in evidence
                ],
            )

    def get_evidence(self, evidence_ids: Sequence[str]) -> list[Evidence]:
        if not evidence_ids:
            return []
        placeholders = ",".join("?" * len(evidence_ids))
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT payload FROM evidence WHERE id IN ({placeholders})", list(evidence_ids)
            ).fetchall()
        return [Evidence.model_validate_json(r["payload"]) for r in rows]

    def list_evidence(self, run_id: str) -> list[Evidence]:
        with self._conn() as conn:
            rows = conn.execute("SELECT payload FROM evidence WHERE run_id=?", (run_id,)).fetchall()
        return [Evidence.model_validate_json(r["payload"]) for r in rows]

    def save_failures(self, failures: Sequence[Failure]) -> None:
        if not failures:
            return
        with self._conn() as conn:
            conn.executemany(
                """INSERT OR REPLACE INTO failures (id, run_id, span_id, category, severity, certainty,
                        detection_method, created_at, payload)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        f.id,
                        f.run_id,
                        f.span_id,
                        str(f.category),
                        str(f.severity),
                        str(f.certainty),
                        f.detection_method,
                        f.created_at.isoformat(),
                        _dump(f),
                    )
                    for f in failures
                ],
            )

    def list_failures(self, run_id: str) -> list[Failure]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM failures WHERE run_id=? ORDER BY created_at ASC", (run_id,)
            ).fetchall()
        return [Failure.model_validate_json(r["payload"]) for r in rows]

    def get_failure(self, failure_id: str) -> Failure | None:
        with self._conn() as conn:
            row = conn.execute("SELECT payload FROM failures WHERE id=?", (failure_id,)).fetchone()
        return Failure.model_validate_json(row["payload"]) if row else None

    def clear_analysis(self, run_id: str) -> None:
        """Remove derived records before re-analysis. Never touches trace data."""
        with self._conn() as conn:
            conn.execute("DELETE FROM failures WHERE run_id=?", (run_id,))
            conn.execute("DELETE FROM evidence WHERE run_id=?", (run_id,))
            conn.execute("DELETE FROM diagnoses WHERE run_id=?", (run_id,))

    def replace_analysis(
        self,
        run_id: str,
        evidence: Sequence[Evidence],
        failures: Sequence[Failure],
        diagnosis: Diagnosis | None = None,
    ) -> None:
        """Replace derived records in a single transaction.

        ``_conn()`` commits once on exit, so either every derived record is
        replaced or none of them is.
        """
        with self._conn() as conn:
            conn.execute("DELETE FROM failures WHERE run_id=?", (run_id,))
            conn.execute("DELETE FROM evidence WHERE run_id=?", (run_id,))
            conn.execute("DELETE FROM diagnoses WHERE run_id=?", (run_id,))
            if evidence:
                conn.executemany(
                    """INSERT OR REPLACE INTO evidence (id, run_id, span_id, kind, description, payload)
                       VALUES (?,?,?,?,?,?)""",
                    [
                        (e.id, e.run_id, e.span_id, str(e.kind), e.description, _dump(e))
                        for e in evidence
                    ],
                )
            if failures:
                conn.executemany(
                    """INSERT OR REPLACE INTO failures (id, run_id, span_id, category, severity,
                            certainty, detection_method, created_at, payload)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    [
                        (
                            f.id,
                            f.run_id,
                            f.span_id,
                            str(f.category),
                            str(f.severity),
                            str(f.certainty),
                            f.detection_method,
                            f.created_at.isoformat(),
                            _dump(f),
                        )
                        for f in failures
                    ],
                )
            if diagnosis is not None:
                conn.execute(
                    """INSERT OR REPLACE INTO diagnoses (id, run_id, cause_status, confidence,
                            created_at, payload)
                       VALUES (?,?,?,?,?,?)""",
                    (
                        diagnosis.id,
                        diagnosis.run_id,
                        str(diagnosis.cause_status),
                        diagnosis.confidence,
                        diagnosis.created_at.isoformat(),
                        _dump(diagnosis),
                    ),
                )

    def save_diagnosis(self, diagnosis: Diagnosis) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO diagnoses (id, run_id, cause_status, confidence, created_at, payload)
                   VALUES (?,?,?,?,?,?)""",
                (
                    diagnosis.id,
                    diagnosis.run_id,
                    str(diagnosis.cause_status),
                    diagnosis.confidence,
                    diagnosis.created_at.isoformat(),
                    _dump(diagnosis),
                ),
            )

    def list_diagnoses(self, run_id: str) -> list[Diagnosis]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM diagnoses WHERE run_id=? ORDER BY created_at ASC", (run_id,)
            ).fetchall()
        return [Diagnosis.model_validate_json(r["payload"]) for r in rows]

    def get_diagnosis(self, run_id: str) -> Diagnosis | None:
        diagnoses = self.list_diagnoses(run_id)
        return diagnoses[-1] if diagnoses else None

    # -- replay -
    def save_replay(self, session: ReplaySession) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO replay_sessions
                       (id, run_id, mode, status, started_at, reproduced, payload)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    session.id,
                    session.run_id,
                    str(session.mode),
                    str(session.status),
                    session.started_at.isoformat(),
                    None if session.reproduced is None else int(session.reproduced),
                    _dump(session),
                ),
            )

    def get_replay(self, session_id: str) -> ReplaySession | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM replay_sessions WHERE id=?", (session_id,)
            ).fetchone()
        return ReplaySession.model_validate_json(row["payload"]) if row else None

    def list_replays(self, run_id: str | None = None, limit: int = 50) -> list[ReplaySession]:
        query = "SELECT payload FROM replay_sessions"
        params: list[Any] = []
        if run_id:
            query += " WHERE run_id=?"
            params.append(run_id)
        query += " ORDER BY started_at DESC LIMIT ?"
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [ReplaySession.model_validate_json(r["payload"]) for r in rows]

    # -- regression tests ---------------------------------------------------
    def save_test(self, test: RegressionTest) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO regression_tests
                       (id, failure_id, run_id, name, status, created_at, payload)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    test.id,
                    test.failure_id,
                    test.run_id,
                    test.name,
                    str(test.status),
                    test.created_at.isoformat(),
                    _dump(test),
                ),
            )

    def get_test(self, test_id: str) -> RegressionTest | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM regression_tests WHERE id=?", (test_id,)
            ).fetchone()
        return RegressionTest.model_validate_json(row["payload"]) if row else None

    def list_tests(self, run_id: str | None = None, limit: int = 100) -> list[RegressionTest]:
        query = "SELECT payload FROM regression_tests"
        params: list[Any] = []
        if run_id:
            query += " WHERE run_id=?"
            params.append(run_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [RegressionTest.model_validate_json(r["payload"]) for r in rows]


def open_store(path: str | Path = "./reprocase.db") -> SqliteStore:
    return SqliteStore(path)


__all__ = ["SqliteStore", "open_store", "utcnow"]
