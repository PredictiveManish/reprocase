# reprocase

Developer infrastructure for investigating failures in AI agent executions: capture the
trajectory, reconstruct it, detect what went wrong, localise the cause with evidence,
reproduce the failure, turn it into a regression test, and check that a fix prevents it.

This is not an observability dashboard with a chat box on top. The engine is deterministic,
the diagnosis is evidence-backed, and a replay that only redraws a trace is never called a
reproduction.

```
capture → reconstruct → detect → diagnose → replay → regression test → verify fix
```

## The problem

An agent can finish without raising anything and still do the wrong thing: it refunds
transaction 102 when the customer asked about 103, treats the string `"maybe"` as an
approval, or calls `process_refund` twice. Error monitoring sees a 200. A trace viewer shows
you a waterfall and leaves the reasoning to you.

This project answers six questions about one execution:

1. What happened? — a reconstructed execution graph, not a log dump.
2. Where did it first diverge? — the earliest operation whose recorded behaviour is wrong.
3. What evidence supports that? — every claim cites a span, a contract clause or an evaluation.
4. Can it be reproduced? — a mocked replay that re-runs your code against recorded tool responses.
5. Can it become a test? — a self-contained pytest file, reviewed and approved by a human.
6. Does the fix work? — the test must fail on the faulty build and pass on the fixed one.

## Quickstart

```bash
pip install -e ".[server,dev]"                            # SDK + engine + API + test deps
python -m refund_agent.cli --scenario wrong_transaction   # capture a failing run
python -m reprocase_server                           # API + dashboard on :8000
```

No install wanted? Run straight from the checkout:

```bash
export PYTHONPATH=$PWD/sdk/python:$PWD/core:$PWD/server:$PWD/examples
python -m refund_agent.cli --scenario wrong_transaction
python -m pytest tests -q          # 140 tests
```

Then open <http://127.0.0.1:8000>, or ingest from the command line:

```bash
curl -X POST localhost:8000/api/ingest \
  -H 'content-type: application/json' \
  -d '{"path":"./agent_runs"}'
```

Instrument your own agent:

```python
from reprocase import Debugger

debugger = Debugger(project="customer-support-agent", storage="./agent_runs")

with debugger.run(task="Process refund for transaction 103") as run:
    with run.span("transaction_lookup", kind="tool",
                  tool_name="lookup_transaction",
                  tool_args={"transaction_id": "103"}) as span:
        result = lookup_transaction("103")
        span.set_tool_response(result)
```

Declare what a correct run looks like, once, and pass it to `run(...)`:

```python
from reprocase_core.models import RunContract, ToolContract, ContractAssertion, AssertionKind

contract = RunContract(
    expected_tools=["lookup_transaction"],
    required_final_span="final_response",
    max_calls={"process_refund": 1},
    requires_before={"process_refund": ["check_eligibility"]},
    assertions=[
        ContractAssertion(name="uses_requested_transaction", kind=AssertionKind.TOOL_ARG_EQUALS,
                          tool="lookup_transaction", arg="transaction_id", expected="103"),
    ],
    tools=[ToolContract(name="process_refund", side_effects=True,
                        required_args={"transaction_id": "str", "amount": "number"})],
)
```

The contract is recorded inside the trace, so the analysis engine never imports your code and
never calls a model to work out what "correct" means.

## Storage

SQLite is the default — one file, no server, nothing to run. PostgreSQL is a first-class
second engine for a shared deployment:

```bash
pip install -e ".[all]"
export REPROCASE_DB=postgresql://user:pass@localhost:5432/reprocase
python -m reprocase_server
```

`open_store()` picks the engine from the DSN; both implement the same `Store` protocol and are
held to the same behaviour by a conformance suite that runs every assertion against both. The
decision, the alternatives (including why Cassandra was rejected) and the revisit triggers are
recorded in [`docs/adr/0001-storage-backend.md`](docs/adr/0001-storage-backend.md).

## Repository layout

```
sdk/python/reprocase/       instrumentation SDK (no dependency on the engine)
core/reprocase_core/
    models/                      entities, contracts, reconstructed graph
    storage/                     store protocol, SQLite + PostgreSQL stores, JSONL ingest
    reconstruction/              flat records -> execution graph + timeline
    detection/                   10 deterministic failure rules
    diagnosis/                   evidence-backed root-cause ranking
    replay/                      recorded / mocked / live replay + side-effect guard
    regression/                  test generation, approval gate, runner
server/reprocase_server/    FastAPI + single-page dashboard
examples/refund_agent/           sample agent, 9 scenarios, contract
tests/{unit,integration,benchmark}
docs/                            architecture, data model, competitors, benchmark
```

## What is actually implemented

| Component | State |
|---|---|
| SDK: runs, nested spans, declared dependencies, redaction, strict mode, JSONL sink | working, tested |
| Normalized model + schema-versioned ingest | working, tested |
| SQLite store (default) and PostgreSQL store (shared deployment) | working, tested against both engines |
| Trajectory reconstruction (parentage vs observation order, orphans, cycles) | working, tested |
| 10 failure categories, evidence refs, severity, certainty | working, tested |
| Diagnosis with `suspected` / `confirmed` / `inconclusive` | working, tested |
| Mocked replay with divergence detection and zero real side effects | working, tested |
| Live replay behind explicit per-operation approval | working, tested |
| Regression generation, approval gate, two-build verification | working, tested |
| API (17 routes, OpenAPI) + minimal dashboard | working |
| Benchmark with ground truth | measured, see `docs/benchmark-results.md` |

140 tests pass (`python -m pytest tests -q`). The 35 storage-conformance tests run against
SQLite always and against a real PostgreSQL when one is reachable (`REPROCASE_TEST_DSN`,
or the bundled `pgserver` package).

## The four claims this project refuses to make

1. **A trace view is not a reproduction.** Recorded replay is labelled
   `is_reproduction: false` and never confirms a diagnosis.
2. **Temporal order is not causation.** When the only link between two operations is that one
   happened first, the diagnosis sets `temporal_only` and says so in a caveat. Causal links
   must come from parentage or from a dependency the application declared (`depends_on=`).
3. **Reproduction is not confirmation.** Replaying a run and seeing the same failure proves
   the failure is deterministic, not that the named operation caused it. Only a counterfactual
   — a test that fails on the faulty build and passes on the fixed one — sets
   `cause_status: confirmed`.
4. **A test that passes on the buggy build proves nothing.** Generated tests are drafts, and
   verification runs them against both builds.

## Limitations, stated plainly

- **Python only, and the trace format is ours.** There is no OpenTelemetry export yet; the
  span model maps onto OTel cleanly, but the adapter is not written.
- **Detection is bounded by contract coverage.** A defect no assertion expresses is invisible.
  See the caveat at the end of `docs/benchmark-results.md` for a concrete example.
- **Replay serves recorded responses by sequence, per tool.** A fix that changes *which* tools
  run can exhaust the recording; the replay then reports `incomplete` rather than inventing a
  response. Generated regression tests use the application's own deterministic fixtures
  instead, which is why they survive a change in trajectory.
- **`contextvars` does not cross threads.** A span opened in another thread must be given its
  parent explicitly; the SDK will not guess.
- **Spans are written when they close.** A hard process kill loses in-flight spans (the run is
  then ingested as `incomplete`, and that is reported as a failure).
- **The benchmark is small and co-developed with the rules.** Read the caveats in
  `docs/benchmark-results.md` before quoting a number.
- **The dashboard is deliberately minimal.** Vanilla JS, no build step, no virtualised lists.
- **No schema migrations.** The DDL is `CREATE TABLE IF NOT EXISTS`. Fine while the schema is
  v1; a deployment with customer data needs Alembic (or equivalent) before the next column
  change.
- **Trace tables grow forever.** No partitioning, no retention policy, no TTL yet.

## Documentation

- [`docs/architecture.md`](docs/architecture.md) — components, invariants, why each layer exists
- [`docs/data-model.md`](docs/data-model.md) — entities, fields, versioning, storage trade-offs
- [`docs/adr/0001-storage-backend.md`](docs/adr/0001-storage-backend.md) — why SQLite by default,
  why PostgreSQL is the second engine, why Cassandra was rejected
- [`docs/competitors.md`](docs/competitors.md) — what LangSmith, Langfuse, Braintrust, Phoenix,
  Promptfoo and AgentOps already do, checked against their docs, and where the gap is
- [`docs/benchmark-results.md`](docs/benchmark-results.md) — measured numbers, generated by the
  benchmark itself

## License

Apache 2.0. See `LICENSE`.
