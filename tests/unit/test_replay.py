"""Replay: what each mode is allowed to claim, and side-effect safety."""

from __future__ import annotations

import pathlib
import tempfile

from reprocase import Debugger
from reprocase_core.models import (
    CauseStatus,
    FailureCategory,
    OperationMode,
    ReplayMode,
    ReplayStatus,
    RunContract,
    ToolContract,
)
from reprocase_core.pipeline import AnalysisPipeline
from reprocase_core.replay import ReplayEngine, ReplayPolicy
from reprocase_core.storage import ingest_trace_file

CONTRACT = RunContract(
    expected_tools=["lookup"],
    max_calls={"refund": 1},
    tools=[
        ToolContract(name="lookup", required_args={"transaction_id": "str"}, side_effects=False),
        ToolContract(
            name="refund",
            required_args={"transaction_id": "str", "amount": "number"},
            side_effects=True,
            ok_field="ok",
        ),
    ],
)

TASK = "Process refund for transaction 103"


class CountingTools:
    """Real tools. A refund is a side effect we can count."""

    def __init__(self) -> None:
        self.refunds = 0

    def lookup(self, transaction_id: str):
        return {"transaction_id": transaction_id, "amount": 100}

    def refund(self, transaction_id: str, amount):
        self.refunds += 1
        return {"ok": True, "refund_id": f"rf_{self.refunds}"}


def make_agent(*, double_refund: bool = False, lookup_id: str = "103", amount=100, extra_tool: str | None = None):
    """A tiny agent with an optional duplicate-refund bug."""

    def agent(task, *, debugger, tools, scenario="none"):
        with debugger.run(
            task,
            input={"task": task, "scenario": scenario},
            contract=CONTRACT.model_dump(mode="json"),
        ) as run:
            with run.span("root", kind="agent"):
                with run.span(
                    "lookup",
                    kind="tool",
                    tool_name="lookup",
                    tool_args={"transaction_id": lookup_id},
                ) as span:
                    span.set_tool_response(tools.lookup(transaction_id=lookup_id))
                with run.span(
                    "refund",
                    kind="tool",
                    tool_name="refund",
                    tool_args={"transaction_id": lookup_id, "amount": amount},
                    side_effect=True,
                ) as span:
                    span.set_tool_response(tools.refund(transaction_id=lookup_id, amount=amount))
                    if double_refund:
                        with run.span(
                            "refund_again",
                            kind="tool",
                            tool_name="refund",
                            tool_args={"transaction_id": lookup_id, "amount": amount},
                            side_effect=True,
                        ) as again:
                            again.set_tool_response(
                                tools.refund(transaction_id=lookup_id, amount=amount)
                            )
                if extra_tool:
                    # A tool that was never recorded: replay has no response for it.
                    getattr(tools, extra_tool)(transaction_id=lookup_id)
                run.set_output({"ok": True})
        return {"ok": True}

    return agent


def _tmpdir() -> str:
    return tempfile.mkdtemp()


def _record(store, tools, *, double_refund=False) -> str:
    directory = tempfile.mkdtemp()
    debugger = Debugger(project="app", storage=directory)
    try:
        make_agent(double_refund=double_refund)(TASK, debugger=debugger, tools=tools)
    finally:
        debugger.close()
    path = next(pathlib.Path(directory).rglob("*.jsonl"))
    return ingest_trace_file(path, store).run_id


# -- recorded --
def test_recorded_replay_is_explicitly_not_a_reproduction(store):
    run_id = _record(store, CountingTools())
    result = ReplayEngine(store).recorded_replay(run_id)
    assert result.session.mode == ReplayMode.RECORDED
    assert result.session.is_reproduction is False
    assert result.session.reproduced is None
    assert "not a reproduction" in result.session.summary
    assert all(op.executed is False for op in result.session.operations)


def test_recorded_replay_never_confirms_a_diagnosis(store, analyzed):
    bundle = analyzed("wrong_transaction")
    engine = ReplayEngine(store)
    result = engine.recorded_replay(bundle.run.id)
    diagnosis = engine.record_verification(bundle.diagnosis, result)
    assert diagnosis.cause_status == CauseStatus.SUSPECTED
    assert diagnosis.verification is None


# -- mocked ---
def test_mocked_replay_reproduces_without_repeating_side_effects(store):
    tools = CountingTools()
    run_id = _record(store, tools, double_refund=True)
    assert tools.refunds == 2, "the recording itself performed two refunds"

    bundle = AnalysisPipeline(store).analyze_run(run_id)
    assert any(str(f.category) == FailureCategory.REPEATED_RETRIES for f in bundle.failures)

    result = ReplayEngine(store, trace_dir=_tmpdir()).mocked_replay(
        run_id, make_agent(double_refund=True), original_failures=bundle.failures
    )

    assert result.session.status == ReplayStatus.COMPLETED
    assert result.session.reproduced is True
    assert result.session.is_reproduction is True
    assert tools.refunds == 2, "the replay must not have executed a third refund"
    assert all(op.mode == OperationMode.MOCKED and not op.executed for op in result.session.operations)


def test_mocked_replay_reports_missing_inputs_as_incomplete(store):
    run_id = _record(store, CountingTools())
    bundle = AnalysisPipeline(store).analyze_run(run_id)

    result = ReplayEngine(store, trace_dir=_tmpdir()).mocked_replay(
        run_id, make_agent(extra_tool="audit_log"), original_failures=bundle.failures
    )
    assert result.session.status == ReplayStatus.INCOMPLETE
    assert result.session.reproduced is None, "an incomplete replay is not evidence"
    assert result.session.missing_inputs


def test_mocked_replay_records_argument_divergence(store):
    run_id = _record(store, CountingTools())
    bundle = AnalysisPipeline(store).analyze_run(run_id)

    result = ReplayEngine(store, trace_dir=_tmpdir()).mocked_replay(
        run_id, make_agent(amount=50), original_failures=bundle.failures
    )
    assert result.session.divergences, "a different argument must be reported as a divergence"
    assert result.session.divergences[0]["kind"] == "tool_arguments"


def test_stop_on_divergence_short_circuits(store):
    run_id = _record(store, CountingTools())
    bundle = AnalysisPipeline(store).analyze_run(run_id)
    engine = ReplayEngine(store, trace_dir=_tmpdir(), policy=ReplayPolicy(stop_on_divergence=True))
    result = engine.mocked_replay(run_id, make_agent(amount=50), original_failures=bundle.failures)
    assert result.session.status == ReplayStatus.INCOMPLETE
    assert "first divergence" in result.session.summary


# -- live -----
def test_live_replay_refuses_unapproved_side_effects(store):
    tools = CountingTools()
    run_id = _record(store, tools)
    before = tools.refunds
    result = ReplayEngine(store, trace_dir=_tmpdir()).live_replay(
        run_id, make_agent(), tools=tools
    )
    assert result.session.status == ReplayStatus.REFUSED
    assert "refund" in result.session.summary
    assert tools.refunds == before, "a refused replay must execute nothing"


def test_live_replay_executes_when_approved(store):
    tools = CountingTools()
    run_id = _record(store, tools)
    before = tools.refunds
    result = ReplayEngine(store, trace_dir=_tmpdir()).live_replay(
        run_id, make_agent(), tools=tools, approved_tools=["refund"]
    )
    assert result.session.status == ReplayStatus.COMPLETED
    assert tools.refunds == before + 1
    assert any(op.executed for op in result.session.operations)


# -- invariants -----
def test_original_trace_is_not_modified(store, analyzed):
    bundle = analyzed("wrong_transaction")
    before = pathlib.Path(bundle.run.trace_file).read_bytes()
    ReplayEngine(store, trace_dir=_tmpdir()).mocked_replay(
        bundle.run.id, _refund_agent(), original_failures=bundle.failures
    )
    assert pathlib.Path(bundle.run.trace_file).read_bytes() == before


def test_replay_creates_a_separate_run(store, analyzed):
    bundle = analyzed("wrong_transaction")
    result = ReplayEngine(store, trace_dir=_tmpdir()).mocked_replay(
        bundle.run.id, _refund_agent(), original_failures=bundle.failures
    )
    assert result.replayed_run_id and result.replayed_run_id != bundle.run.id
    replay_run = store.get_run(result.replayed_run_id)
    assert str(replay_run.mode) == "replay"
    assert replay_run.replay_of == bundle.run.id


def test_replay_of_a_clean_run_reports_no_reproduction(store, analyzed):
    bundle = analyzed("none")
    result = ReplayEngine(store, trace_dir=_tmpdir()).mocked_replay(
        bundle.run.id, _refund_agent(), original_failures=bundle.failures
    )
    assert result.session.reproduced is False
    assert "no detected failure" in result.session.summary


def _refund_agent():
    from refund_agent.agent import run_refund_agent

    return run_refund_agent
