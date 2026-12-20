# Competitive landscape

Checked against each vendor's public documentation on **2026-12-20**. This is a snapshot of
what the docs describe; it is not a claim about private roadmaps, and any statement below can
be invalidated by a release. Links are given so the reader can check the claim rather than
trust this file.

The purpose of this document is narrow: to avoid rebuilding what already exists, and to name
the gap we are actually betting on.

## Summary

| Product | Tracing | Datasets + evals | Trace → test case | Re-run a captured run | Deterministic mocked replay | Evidence-backed causal localisation | Generated test source |
|---|---|---|---|---|---|---|---|
| LangSmith | yes | yes | yes (add trace to dataset) | yes (`langsmith replay`, real execution) | not documented | assisted investigation (`langsmith investigate`, CLI groups by step/error) | no (dataset examples, not code) |
| Langfuse | yes (OTel) | yes | yes (dataset items from traces) | experiments re-run the app over a dataset | not documented | no | no |
| Braintrust | yes | yes | yes (turn failures into a dataset) | eval runs the app over a dataset | not documented | "Patterns" surfaces recurring issues with evidence | no |
| Arize Phoenix | yes (OTel) | yes | yes (failed runs → dataset examples) | experiments | not documented | no | no |
| Promptfoo | via OTel spans | yes (declarative config) | yes (author the test yourself) | no — it is an eval harness | not documented | no | the config *is* the test |
| AgentOps | yes | limited | no | "time travel debugging / replay" marketed; docs describe replaying recorded sessions | not documented | no | no |

"Not documented" means: I could not find it described in the current public documentation. It
does not mean the capability is absent — several of these products ship weekly.

## What each one actually does

### LangSmith

The closest product to this one, and the most important to be accurate about. Beyond tracing
and offline/online evaluation over datasets, the CLI (`v0.5.0`+) ships an investigation
workflow:

- `langsmith investigate` compares a time window against a baseline, groups the newest failed
  runs **by step and error**, marks each group new or ongoing, and lists evidence trace IDs.
- `langsmith replay` takes the evidence traces and **runs your command once per trace**, with
  the trace's root inputs on JSON stdin and `LANGSMITH_REPLAY_TRACE_ID` in the environment. It
  returns a verdict (`fixed`, `partially_fixed`, `not_fixed`, `not_run`) and has
  `--fail-on` for CI.
- `langsmith verify` checks that failures stopped after a fix went live.
- Studio can clone a remote thread into a locally running agent.

Sources: [LangSmith CLI](https://docs.langchain.com/langsmith/langsmith-cli),
[Evaluation](https://docs.langchain.com/langsmith/evaluation),
[Observability in Studio](https://docs.langchain.com/langsmith/observability-studio).

**Read their own warning carefully**: "Replays run your app for real, so check the cases with
`--dry-run` first." That is the honest description of what it is — re-execution against live
dependencies. It is a different primitive from substituting recorded tool responses.

### Langfuse

Open-source, OpenTelemetry-based. Tracing with sessions, prompt management with versions and
labels, datasets with **dataset versioning** ("re-run experiments on historical dataset
versions… reproduce exact results"), experiments, LLM-as-judge and code evaluators, and a CI
experiment action with a `RegressionError` that fails a build.

Sources: [Langfuse docs](https://langfuse.com/docs),
[Datasets](https://langfuse.com/docs/evaluation/experiments/datasets),
[Evaluate experiments](https://langfuse.com/docs/evaluation/get-started/evaluate-experiments).

The reproducibility they solve is *dataset-level* (pin the dataset version so an experiment is
comparable). It is not execution-level: there is no documented way to take one captured run,
substitute its tool responses and re-execute the agent to see whether the same failure returns.

### Braintrust

The workflow their docs describe is very close to ours at the level of intent: capture traces →
"Patterns" surface recurring issues **with supporting evidence** → turn failures into a dataset
→ run an eval to reproduce and to verify a fix → monitor.

Sources: [Braintrust docs](https://docs.braintrust.dev/),
[Verify fixes with evals](https://docs.braintrust.dev/evaluation-quickstart),
[Examine traces](https://docs.braintrust.dev/observe/examine-traces).

Their own guidance for building the dataset is worth quoting, because it is the same problem we
solve differently: "Don't use a failing trace's output as its expected output. Correct the
expected output, or leave it empty and rely on the scorer." We express that expected output as
a typed assertion copied from a declared contract, rather than as free text scored by a judge.

### Arize Phoenix

OpenTelemetry/OpenInference tracing with span kinds, sessions, project evaluators, annotations
and experiments. Explicitly supports "save the runs that fail as dataset examples, then run an
experiment to evaluate a change to your agent on them".

Sources: [What is Phoenix](https://arize.com/docs/phoenix),
[Instrument your agent](https://arize.com/docs/phoenix/tracing/how-to-tracing/setup-tracing),
[Running evals on traces](https://arize.com/docs/phoenix/tracing/how-to-tracing/feedback-and-annotations/evaluating-phoenix-traces).

### Promptfoo

A declarative eval and red-team harness with the strongest *assertion vocabulary* of the group:
`trajectory:tool-used`, `trajectory:tool-args-match`, `trajectory:tool-sequence`,
`trajectory:step-count`, `trace-span-count`, `trace-span-duration`, `trace-error-spans`.

Sources: [Tracing](https://www.promptfoo.dev/docs/tracing/),
[Deterministic metrics](https://www.promptfoo.dev/docs/configuration/expected-outputs/deterministic/),
[Trace-based agent evals](https://www.promptfoo.dev/docs/guides/trace-based-agent-evals/).

This is a real overlap with our assertion layer, and we should say so: our `AssertionKind` set
is narrower than theirs. The difference is direction of work. Promptfoo starts from a config you
write and evaluates providers against it; we start from a captured failure, localise it, and
emit the assertions for you.

### AgentOps

Session-level observability: automatic provider instrumentation, decorators, session waterfall,
tree view, cost tracking. Marketing names "Time Travel Debugging — rewind and replay agent runs
with point in time precision".

Sources: [AgentOps docs](https://docs.agentops.ai/v2/introduction),
[Core concepts](https://docs.agentops.ai/v2/concepts/core-concepts),
[agentops.ai](https://www.agentops.ai/).

The public docs I could reach describe session replay as visualising recorded events
(waterfall, drilldown). I did not find a documented mechanism that re-executes the application
with substituted tool responses and reports whether the failure returned.

## The gap we are betting on

Four specific things, each checkable by reading the table above and the linked docs.

**1. Deterministic mocked replay of one captured run, with side-effect gating.**
LangSmith's `replay` re-runs the app for real (their docs say so and warn about it). Datasets
in Langfuse/Braintrust/Phoenix re-run the app over examples. None of the docs describe serving
*this run's* recorded tool responses to *this run's* agent, per-operation, with a divergence
report when the arguments change, and a hard refusal to execute anything that can change the
world. That is what `replay/mocked` does, and the benchmark measures the number of real side
effects executed during 70 replays: **0**.

**2. A diagnosis with a machine-checkable certainty state.**
The others surface evidence — Braintrust "Patterns", LangSmith `investigate` grouping failures
by step and error. That is evidence *presentation*, usually produced by an LLM-assisted
investigation. We produce a deterministic ranking over a causal graph (parentage plus declared
data dependencies) that must end in one of `suspected`, `confirmed` or `inconclusive`, must
cite evidence ids that exist in the store, and **cannot be promoted to `confirmed` by
correlation or by reproduction** — only by a counterfactual. Whether that distinction matters
to a given team is a judgement call; we think it is the difference between a debugging tool and
a plausible-sounding one.

**3. Regression test generation as editable source, with a two-build gate.**
"Add this trace to a dataset" is the industry-standard answer and it is a good one for
evaluation-driven teams. We generate a self-contained pytest module instead — origin header,
embedded recorded calls, explicit assertions, no network — and we verify it by running it
against the faulty build (must fail) and the fixed build (must pass). A test that passes on
both is reported as not correct, which is the failure mode of trace-to-dataset workflows that
nobody measures.

**4. Local-first and framework-independent.**
No account, no API key, no SaaS dependency for the core loop; SQLite and a JSONL file. The
engine does not call a model at all, so results are reproducible and the benchmark means
something. This matters less to a team already standardised on LangSmith and more to a team
that cannot send production traces to a vendor.

## What we are not competing on

- **Breadth of integrations.** They have hundreds. We have one adapter and a protocol.
- **Evaluation depth.** LLM-as-judge, pairwise comparison, annotation queues, calibrated
  judges — they have them, and re-implementing them would be a distraction.
- **Prompt management.** Not our problem.
- **Scale.** We have not tested beyond thousands of spans per run. They have.

## Honest positioning

If a team is on LangSmith and wants an LLM agent to triage production failures, `investigate` +
`replay` is a strong, already-shipped workflow, and we should not pretend otherwise. The wedge
is narrower: teams that need a *deterministic, locally reproducible* answer to "what broke, can
you prove it, and can you stop it coming back" — with a test they own, in their own repo,
verified against both builds.

The differentiation must be demonstrated, not asserted. `docs/benchmark-results.md` is that
demonstration, including the parts where the approach is weak: recall is bounded by contract
coverage, and the benchmark is small and co-developed with the rules.
