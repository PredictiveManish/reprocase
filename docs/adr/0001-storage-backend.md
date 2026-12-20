# ADR 0001 — Storage backend

- **Status:** accepted (2026-12-20)
- **Supersedes:** nothing
- **Affects:** `core/reprocase_core/storage/`, `server/`

## Context

The engine persists two very different kinds of data:

**Trace data** — spans, events, evaluations, artifacts. Append-only, written once at
ingest, read whole per run, never updated. A refund-agent run is ~6 spans and ~11 records;
a large agent might produce hundreds of spans per run.

**Analysis data** — failures, evidence, diagnoses, replays, regression tests. Written by the
engine, **re-written on every re-analysis**, read immediately afterwards, and queried across
runs (the runs list, the tests list, project counts).

The access patterns that constrain the choice:

| Operation | Shape | Frequency |
|---|---|---|
| `ingest_trace_file` | 1 run + N children, insert-only | per capture |
| `analyze_run` → `replace_analysis` | delete 3 tables for a run, re-insert, **atomically** | per analysis |
| `list_runs` | filter by project, `ORDER BY started_at DESC`, **count failures per run** | every dashboard load |
| `get_run` + `list_spans` | one partition, ordered by `seq` | per run view |
| `get_diagnosis` | latest for a run | per run view |
| `list_tests` | filter by run or global, newest first | per tests view |

Deployment contexts: a developer running `pip install` and nothing else, and a shared
server several people read from.

## Decision

**SQLite is the default. PostgreSQL is supported as a first-class second engine, selected by
DSN.**

- `open_store(dsn)`: `postgresql://…` → `PostgresStore`, anything else → `SqliteStore`.
- Both implement the same `Store` protocol and are held to the same behaviour by
  `tests/integration/test_store_conformance.py`, which runs every assertion against both
  engines.
- `REPROCASE_DB` accepts either form, so the server switches with one environment
  variable and no code change.
- PostgreSQL is not required for anything: the SDK, the engine and the full test suite run
  without it.

## Consequences

**Positive**

- Local development stays `pip install` + one file. No server, no daemon, no Docker.
- A shared deployment gets real types (`timestamptz`, `jsonb`, `boolean`), a connection pool,
  and `ON DELETE CASCADE` so deleting a run cannot orphan its children.
- `replace_analysis` made re-analysis atomic on **both** engines. This was a latent bug in the
  SQLite-only version: `clear_analysis` followed by three separate writes left a window where a
  run had no failures but a stale diagnosis. The migration forced the fix.
- PostgreSQL's `ANY(%s)` replaces SQLite's generated `IN (?,?,…)` placeholder lists, so
  evidence lookups no longer grow a query string with the number of ids.

**Negative**

- Two implementations of ~450 lines each. The SQL is duplicated deliberately: the dialects
  differ in types, upsert syntax and placeholders, and a generator that hides that is harder to
  review than two files you can read side by side. The conformance suite is the mitigation.
- `psycopg[binary,pool]` is a real dependency for the PostgreSQL path (imported lazily, so the
  SQLite path does not need it).
- Two engines mean two sets of operational knowledge, even if only one is used at a time.

**Neutral**

- The document-over-columns layout is unchanged: typed columns for the fields that are
  filtered or ordered on, `jsonb`/`TEXT` payload as the authoritative record.
- No ORM. Three joins and a dozen upserts do not justify a session lifecycle.

## Alternatives considered

### Cassandra (proposed, rejected for now)

**Where it genuinely fits.** The span table is close to a textbook Cassandra partition:
`PRIMARY KEY (run_id, seq)`, append-only writes, one partition per execution, single-partition
read. Write throughput and multi-region ingest are real strengths.

**Why it was rejected at this stage.**

1. **Cross-entity queries.** `list_runs` needs a failure count per run and an ordering across
   partitions. Cassandra has no joins and no cross-partition `ORDER BY`; the count becomes a
   denormalised column maintained on every re-analysis, and every dashboard filter wants a
   different partition key.
2. **Read-after-write.** Ingest → analyse → read back happens within milliseconds, on data the
   engine just wrote. Cassandra's tunable consistency turns that into an operational
   decision per query, and `QUORUM` on a single-node dev setup is meaningless.
3. **Delete-then-rewrite.** Re-analysis deletes and re-inserts derived records. Cassandra has
   no multi-partition transactions (LWT is single-partition and slow), so a crash mid-sequence
   leaves partially-applied analysis — the exact failure `replace_analysis` exists to prevent.
   It also generates tombstones on every re-analysis of the same run, which is the workload
   Cassandra handles worst.
4. **Local development.** Cassandra has no embedded mode. Choosing it would remove the
   product's zero-setup local story, which is a stated differentiator, for scale nobody has
   measured.

**Volume check.** 10⁶ runs ≈ 10⁷–10⁸ rows. A single PostgreSQL instance with the indexes in
this schema handles that comfortably. Cassandra starts earning its keep around 10⁹ spans or
genuinely multi-region ingest.

**Revisit trigger.** If ingest exceeds roughly 10⁹ spans, or trace writes must be
multi-region active-active, revisit Cassandra **for the span table only**, keeping the analysis
tables relational. That split adds a second system to operate, which is why it is not the
default.

### PostgreSQL only

Rejected: it removes local-first development for a product whose first user is a developer on a
laptop, and it makes the 105-test suite require a database server.

### SQLite only

Rejected: it forces a single-writer deployment model on any team that wants to share traces, and
`list_runs` under concurrent readers is where SQLite starts to hurt.

### An ORM (SQLAlchemy / SQLModel)

Rejected: the entity set is small and stable, the queries are three joins and a dozen upserts,
and an ORM adds a dependency plus a session lifecycle to manage. If the schema grows to dozens
of tables with relationships, revisit.

### A graph database

Rejected: an execution graph is a tree plus declared dependency edges, read whole, for runs of
tens to hundreds of spans. SQLite or PostgreSQL returns that in one query.

## Verification

- `tests/integration/test_store_conformance.py` — 35 assertions, each run against both engines
  (17 behaviours × 2, plus a DSN factory test). Includes: idempotent `replace_analysis`,
  newest-first ordering with failure counts, boolean and `None` round-trips
  (`reproduced=None` must not become `False`), cascade deletes, and "the same trace produces the
  same analysis on both engines".
- The full API was exercised against a real PostgreSQL 16.2 server: ingest 9 runs → analyse →
  run detail → mocked replay → regression generation → three re-analyses with no duplicate
  rows.

## Known gaps

- No migration tool (Alembic or otherwise). The DDL is `CREATE TABLE IF NOT EXISTS`; an
  existing deployment with a changed column would need a real migration path. Acceptable while
  the schema is v1 and `schema_version` gates ingest, not acceptable once a customer has data.
- No read replicas, partitioning or retention policy. Trace tables grow forever; a TTL or a
  `DELETE FROM runs WHERE started_at < …` job is the obvious next step.
- The SQLite store does not enforce foreign keys on delete; it deletes children explicitly.
  Behaviour matches (the conformance suite proves it), implementation differs.
