# Data model

## Entities

```
Project 1──* Run 1──* Span 1──* SpanEvent
                 │         └──* Artifact
                 ├──* Evaluation
                 ├──* Evidence ──▶ (span | event | evaluation | contract | replay)
                 ├──* Failure ──* Evidence
                 ├──* Diagnosis ──▶ Failure (symptom) + CauseCandidate[]
                 ├──* ReplaySession ──▶ Run (the replay)
                 └──* RegressionTest ──▶ Failure (origin) + TestResult[]
```

### Project

| Field | Type | Notes |
|---|---|---|
| `id` | str | derived from the name |
| `name` | str | unique; the SDK's `project=` |
| `created_at` | datetime | |

### Run

| Field | Type | Notes |
|---|---|---|
| `id` | str | `run_<16 hex>` |
| `project_id` | str | FK |
| `task` | str | the instruction the agent was given |
| `status` | enum | `ok`, `error`, `incomplete`, `cancelled` |
| `mode` | enum | `record` or `replay` |
| `replay_of` | str? | set on replay runs; the original is never modified |
| `started_at`, `ended_at`, `duration_ms` | | duration is measured with `perf_counter`, not by subtracting wall clocks |
| `input`, `output`, `error` | JSON | redacted at capture time |
| `contract` | JSON | the declared expectations for this task, validated into `RunContract` on use |
| `metadata` | JSON | application-supplied |
| `agent_version`, `app_version`, `sdk_version` | str? | for correlating a regression with a release |
| `trace_file` | str? | provenance |
| `ingested_at` | datetime | |

### Span

| Field | Type | Notes |
|---|---|---|
| `id` | str | `sp_<12 hex>` |
| `run_id`, `parent_span_id` | str, str? | parentage is *declared*, not inferred from time |
| `name`, `kind` | str, enum | `agent`, `tool`, `model`, `decision`, `custom` |
| `status` | enum | `ok`, `error`, `cancelled`, `incomplete` |
| `seq` | int | observation order (record write order) |
| `started_at`, `ended_at`, `duration_ms` | | |
| `input`, `output` | JSON | |
| `error` | `ErrorInfo`? | type, message, stack; **never locals** |
| `tool_name`, `tool_args`, `tool_response` | | |
| `attempt`, `retries` | int | retry accounting |
| `side_effect` | bool | what the replay guard reads |
| `model` | `ModelInfo`? | provider, name, params, usage |
| `attributes` | JSON | free-form |
| `depends_on` | str[] | span ids this operation read data from |

`Span.operation` = `tool_name or name`. It is the stable identity used to match an operation
across runs, replays and tests.

**Note on `null`.** A tool that legitimately returns `null` is indistinguishable from an
unrecorded output. Schema assertions therefore treat `null` as "no response to validate".

### Evidence

The unit of "show me". Kinds: `span_field`, `run_field`, `event`, `evaluation`, `contract`,
`replay`. Fields: `locator` (a dotted path such as `tool_args.transaction_id`), `excerpt` (the
observed value, already redacted), and the id of the record it points at.

Every `Failure` carries `evidence_ids`; every `Diagnosis` cites evidence; a candidate with no
evidence is not allowed to be the primary cause.

### Failure

`category` (10 values), `severity` (`info`…`critical`), `certainty` (`observed` / `inferred` /
`weak`), `detection_method` (`rule:<name>/v1`), `title`, `detail`, `evidence_ids`,
`attributes`.

`certainty` describes the *detection*: `observed` means the fact is directly in the trace,
`inferred` means it comes from comparing the trace to a declared contract, `weak` means a
heuristic that may be a false positive.

### Diagnosis

`cause_status` (`suspected` / `confirmed` / `inconclusive`), `confidence`, `symptom`,
`earliest_divergence`, `candidates[]` (with `relation`, `score`, `evidence_ids`, `caveats`),
`primary_cause`, `downstream_impact`, `temporal_only`, `verification`, `narrative`, `caveats`.

`cause_status` and `confidence` are owned by the deterministic engine. A summariser may only
write `narrative`.

### Atomicity of analysis

Analysis is a delete-then-write: re-analysing a run replaces its failures, evidence and
diagnosis. `Store.replace_analysis(run_id, evidence, failures, diagnosis)` performs that in one
transaction, so a run can never be left with no failures and a stale diagnosis. Both engines
implement it; the pipeline calls it instead of four separate writes.

### ReplaySession

`mode`, `status` (`completed` / `incomplete` / `refused` / `failed`), `operations[]` (per
operation: `mode`, `executed`, `approved`, `matched_recording`, `divergence`), `replayed_run_id`,
`reproduced` (`true` / `false` / `null`), `missing_inputs`, `divergences`, `is_reproduction`,
`policy`.

`reproduced: null` means "we do not know", which is different from `false`.

### RegressionTest

`status` (`draft` / `approved` / `rejected`), `code`, `spec` (the structured test),
`origin` (run, failure, category, detection method, operation, generation mode), `results[]`
(each with `agent_variant`), `last_result`.

## Versioning

Every persisted record carries `schema_version` (currently `1`).

- Ingest **refuses** a record whose `schema_version` is greater than the engine understands,
  with an error naming both versions. It does not reinterpret it.
- Ingest accepts older versions and records a warning.
- The JSON payload is the authoritative record, so adding an optional field never needs a
  migration.

## Storage engines

Two implementations of one protocol, selected by DSN (`open_store`):

| | SQLite | PostgreSQL |
|---|---|---|
| Use | local development, single user | shared deployment, several readers |
| Setup | none | a server and `pip install "reprocase[postgres]"` |
| Types | `TEXT`, `INTEGER` | `timestamptz`, `jsonb`, `boolean` |
| Payload | `TEXT` (JSON string) | `jsonb` (parsed by the driver) |
| Deleting a run | explicit child deletes | `ON DELETE CASCADE` |
| Concurrency | single writer | connection pool |

Both satisfy the same conformance suite, including "the same trace produces the same analysis
on both engines". Rationale and rejected alternatives: `adr/0001-storage-backend.md`.

## Storage: why documents over columns

Each table has typed columns for the fields the product filters, sorts or joins on, plus a
`payload` column holding the complete JSON entity.

**What this buys:** no migration for a new optional field; a record round-trips exactly as it
was written; the payload can be handed to another service as-is.

**What it costs:** queries cannot filter on arbitrary fields without an index; a rename needs a
data migration anyway; and the columns are duplicated data that can drift from the payload (the
columns are written from the model, so they cannot drift *silently* — the tests compare them).

**Why not an ORM:** the entity set is small and stable, the queries are three joins, and
SQLAlchemy would add a dependency and a session lifecycle to manage for no gain at this size.

**Why not a graph database:** an execution graph is a tree plus declared dependency edges, read
whole, for runs with tens to hundreds of spans. Either engine returns that in one query.

## The record format

One JSON object per line:

```json
{"schema_version": 1, "type": "span", "run_id": "run_…", "project": "refund-agent",
 "seq": 4, "ts": "2026-12-20T06:29:21.087265+00:00", "data": { … }}
```

`type` is one of `run_start`, `span`, `event`, `evaluation`, `artifact`, `run_end`,
`instrumentation_error`. Child records inherit `run_id` from the envelope at ingest, so each
persisted entity is self-describing.
