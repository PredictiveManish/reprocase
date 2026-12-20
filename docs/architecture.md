# Architecture

## The shape of the system

```
 application                     this repository
 ─────────────                   ─────────────────────────────────────────────────
 agent code
   │  Debugger / run / span
   ▼
 reprocase  ──writes──▶  <storage>/<project>/<run>.jsonl
   (SDK, no engine dependency)          │
                                        │  ingest (storage/ingest.py)
                                        ▼
                              normalized entities in SQLite
                                        │
                              reconstruct (reconstruction/)
                                        ▼
                              ExecutionGraph  ──▶  detect (detection/)
                                        │              │
                                        │              ▼
                                        │           failures + evidence
                                        ▼              │
                                    diagnose (diagnosis/)
                                        │              ▼
                                        │           Diagnosis
                                        ▼
                              replay (replay/) ──▶ new run, separate trace
                                        │
                              regression (regression/) ──▶ pytest source
                                        │
                              verify: fails on faulty build, passes on fixed build
```

The SDK knows nothing about SQLite, the rules or the API. That separation is deliberate: a
team can adopt instrumentation without adopting a backend, and the backend can be swapped
(SQLite → PostgreSQL) without touching the SDK.

## Why each layer exists

### 1. SDK (`sdk/python/reprocase`)

Writes an append-only, schema-versioned JSONL trace. Design choices that matter:

- **One record per span, written on close.** Buffering in the span object keeps overhead to a
  single JSON encode per operation (measured: ~0.05 ms/span).
- **`seq` and `parent_span_id` are separate.** `seq` is observation order; `parent_span_id` is
  declared structure. Conflating them is how trace viewers end up claiming a slow operation
  caused a later error.
- **`depends_on=[...]`** lets the application declare which earlier span an operation *read
  data from*. This is what turns "the lookup happened before the response" into "the response
  used the lookup's output", and it is what the diagnosis engine uses for causal ranking.
- **Instrumentation never crashes the host.** Failures are reported to stderr and recorded as
  an `instrumentation_error` record unless `strict=True`.
- **Redaction is on by default** and keyed on field names plus a small set of credential
  shapes. It does not redact ids — over-redaction destroys debuggability.

### 2. Storage (`core/.../storage`)

`Store` is a protocol with two implementations: `SqliteStore` (default, one file, no server) and
`PostgresStore` (shared deployment, selected by DSN). One table per entity with typed columns
for the fields the product filters on (`run_id`, `status`, `category`, timestamps) plus the full
payload as the authoritative record.

Both engines are held to the same behaviour by `tests/integration/test_store_conformance.py`,
which runs every assertion against each of them — that suite is the reason two implementations
are safe. Rationale, rejected alternatives and revisit triggers are in
[`adr/0001-storage-backend.md`](adr/0001-storage-backend.md); field-level detail is in
[`data-model.md`](data-model.md).

Ingest is strict about *structure* and tolerant about *content*: unknown fields are preserved,
an unknown `schema_version` is refused rather than reinterpreted.

### 3. Reconstruction (`core/.../reconstruction`)

Builds `ExecutionGraph` from spans, events and evaluations. Invariants:

1. every span appears exactly once in `order`;
2. a span whose declared parent is missing is kept, attached at the root, and flagged `orphan`;
3. parentage cycles are broken deterministically and recorded in `warnings`;
4. `order` follows *start* time, because a parent span closes last but begins first.

`causal_relation(a, b)` answers `same` / `parentage` / `dependency` / `None`, following
parentage and declared dependencies transitively. `None` means the trace declares no
relationship — and the diagnosis engine may not invent one.

### 4. Detection (`core/.../detection`)

Ten rule functions, each a pure function of the graph plus the declared contract:

| Category | Trigger | Certainty |
|---|---|---|
| `tool_execution_error` | tool span raised, or its `ok_field` is falsy | observed |
| `invalid_tool_arguments` | missing or wrongly typed declared arguments | inferred |
| `tool_timeout` | timeout error type/message, or declared timeout exceeded | observed / inferred |
| `missing_expected_tool_call` | a required tool never ran | inferred |
| `invalid_output_schema` | response does not match the declared schema | inferred |
| `failed_assertion` | recorded evaluation failed, or a contract assertion was violated | observed / inferred |
| `unexpected_state_transition` | prerequisite or allowed-successor violated | inferred |
| `missing_task_completion` | required final operation never ran | inferred |
| `repeated_retries` | operation ran more than allowed, or retry counter exceeded | observed |
| `execution_termination` | run ended in error/incomplete, or a span never closed | observed |

Two rules of hygiene:

- **A rule that needs a fact the trace lacks does not fire.** No contract, no contract rules.
- **A recovered transient error is `info`, not a failure.** If a later attempt of the same
  operation succeeded, the failure is still recorded (it is evidence) but at `info` severity
  with `recovered_by_retry: true`, so it is not presented as something that blocked the task.

Rule ids are stable strings in `Failure.detection_method` (`rule:tool_timeout/v1`), so any
result can be traced back to the code that produced it.

### 5. Diagnosis (`core/.../diagnosis`)

Picks a **symptom** (the failure a developer notices at the end), finds the **earliest
divergence**, and ranks **candidate causes** by:

```
score = relation_weight + certainty_weight + 0.10 * severity + 0.10 * earliness
```

with `relation_weight`: `causal_ancestor` 0.34, `same_operation` 0.30, `declared_dependency`
0.30, `temporal_predecessor` 0.10, downstream excluded.

Then it decides, conservatively:

- no candidate above 0.34 → `inconclusive`;
- two candidates within 0.06 of each other → `inconclusive`, and it names both rather than
  picking one arbitrarily;
- otherwise → `suspected`, confidence capped at 0.82.

`confirmed` is set by `confirm(..., counterfactual=True)` only — the caller that ran a
regression test against both builds. `record_verification` (replay) attaches a `Verification`
and raises confidence to 0.75, but leaves the status at `suspected` and adds a caveat saying
why.

Two guards worth knowing:

- a state-transition failure that merely restates an omission ("Y ran without X" vs "X never
  ran") is folded into the omission, so the diagnosis names the operation that should have run;
- an `EvidenceSummarizer` may only write `narrative`. If it touches status, confidence or
  candidates, `apply_narrative` restores them and raises.

### 6. Replay (`core/.../replay`)

| Mode | Executes code | Executes side effects | `is_reproduction` |
|---|---|---|---|
| `recorded` | no | no | **false** |
| `mocked` | yes, against recorded responses | **never** | true only if the failure signature returns |
| `live` | yes, against real dependencies | only per-operation approved | true only if the signature returns |

Mocked replay hands the agent a `MockedTools` provider that serves recorded responses *in
sequence per tool*. Sequence matching is what makes divergence detectable: if the agent now
asks for transaction 999 where the recording has 103, that is reported as a divergence rather
than silently served a plausible answer. When the recording runs out, the replay is
`incomplete` and `reproduced` stays `null` — an incomplete replay is not evidence.

Live replay wraps real tools in `GatedTools`; a side-effecting operation that was not approved
by name raises before it runs, and the session is `refused`. There is no wildcard approval.

Every mode writes a **new** run with `mode=replay` and `replay_of=<original>`. The original
trace file is never modified (a test asserts the bytes are unchanged).

### 7. Regression (`core/.../regression`)

`select_failure` picks the failure that can be encoded most specifically (a declared contract
assertion beats a category rule beats "did not crash"), so a test is not generated from an
assertion whose predicate cannot be recovered.

`RegressionGenerator` renders a self-contained pytest module: origin header, embedded recorded
calls, the application entrypoint, and explicit `expect.*` assertions. Generation is a pure
function of structured evidence — the same run produces byte-identical code (tested).

Approval is a gate, not a suggestion: `run_test` refuses a draft, `materialize` refuses a
rejected test. Verification runs the approved test twice — against the faulty build and the
fixed one — and only `fails on v1, passes on v2` counts as a correct test.

## End-to-end invariants enforced by tests

- analysis never mutates trace records;
- a diagnosis always cites evidence that exists in the store;
- a diagnosis is never `confirmed` without a counterfactual;
- a replay never executes a real side effect;
- a draft test never runs;
- a generated test separates the faulty build from the fixed one for all seven scenarios.

## Extension points

- **Framework adapters** (LangGraph, CrewAI, OpenAI Agents SDK): implement a span mapper that
  produces the same records. Nothing in the core needs to change.
- **OTel export**: the span model maps onto OTel spans; a `Sink` implementation is the only
  new code needed.
- **Another engine**: implement `Store` and add it to the conformance suite. Detection,
  diagnosis, replay and regression depend on the protocol, not on a specific database.
- **LLM-assisted summarisation**: implement `EvidenceSummarizer`. It cannot change a verdict.

## What was deliberately not built

Kafka, Redis, a graph database, a job queue, microservices, a React build step, an LLM in the
detection path. None of them had a demonstrated requirement at this size. The one place a
model would be tempting — deciding whether a run was correct — is exactly where a
deterministic contract is more useful and more honest.
