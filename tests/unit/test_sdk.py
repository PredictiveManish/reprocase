"""SDK: redaction, truncation, span nesting, exception safety, strict mode."""

from __future__ import annotations

import json

import pytest

from reprocase import ConfigurationError, Debugger, InstrumentationError
from reprocase.redact import REDACTED, Redactor


def _records(storage, project, run_id):
    path = storage / project / f"{run_id}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# -- redaction -
def test_secret_keys_are_redacted():
    redactor = Redactor()
    payload = {
        "api_key": "sk-abcdefghijklmnopqrstuvwx", # fake key not actual one
        "nested": {"Authorization": "Bearer abcdefghijklmnop", "note": "fine"},
        "amount": 2450,
    }
    out = redactor.redact(payload)
    assert out["api_key"] == REDACTED
    assert out["nested"]["Authorization"] == REDACTED
    assert out["nested"]["note"] == "fine"
    assert out["amount"] == 2450


def test_secret_values_are_scrubbed_even_under_a_harmless_key():
    redactor = Redactor()
    out = redactor.redact({"comment": "use sk-abcdefghijklmnopqrstuvwx for the call"})
    assert "sk-abcdefghijklmnopqrstuvwx" not in out["comment"]
    assert "REDACTED" in out["comment"]


def test_transaction_ids_are_not_redacted():
    """Over-redaction destroys debuggability: ids must survive."""
    redactor = Redactor()
    out = redactor.redact({"transaction_id": "103", "card_number": "4111111111111111"})
    assert out["transaction_id"] == "103"
    assert out["card_number"] == REDACTED


def test_truncation_is_marked_not_silent():
    redactor = Redactor(max_str_len=20)
    out = redactor.redact({"blob": "x" * 100})
    assert "truncated" in out["blob"]
    assert out["blob"].startswith("x" * 20)


def test_capture_io_false_records_digests_not_content(tmp_path):
    debugger = Debugger(project="p", storage=tmp_path, capture_io=False)
    with debugger.run("task", input={"secret_ish": "hello world"}) as run:
        with run.span("lookup", kind="tool", tool_args={"transaction_id": "103"}) as span:
            span.set_output("refunded")
    debugger.close()
    records = _records(tmp_path, "p", run.id)
    start = next(r for r in records if r["type"] == "run_start")
    assert start["data"]["input"]["__withheld__"] is True
    assert "hello world" not in json.dumps(records)
    span = next(r for r in records if r["type"] == "span")["data"]
    assert span["output"]["__withheld__"] is True
    assert span["tool_args"]["__withheld__"] is True


# -- structure -
def test_nested_spans_record_parentage_and_order(tmp_path):
    debugger = Debugger(project="p", storage=tmp_path)
    with debugger.run("task") as run:
        with run.span("outer", kind="agent") as outer:
            with run.span("inner", kind="tool", tool_name="lookup") as inner:
                inner.set_output({"ok": True})
            outer.set_output({"done": True})
    debugger.close()

    records = [r for r in _records(tmp_path, "p", run.id) if r["type"] == "span"]
    spans = {r["data"]["name"]: r for r in records}
    assert spans["inner"]["data"]["parent_span_id"] == spans["outer"]["data"]["id"]
    assert spans["outer"]["data"]["parent_span_id"] is None
    assert spans["inner"]["seq"] < spans["outer"]["seq"], "the inner span is written first"


def test_exception_is_recorded_and_not_suppressed(tmp_path):
    debugger = Debugger(project="p", storage=tmp_path)
    with pytest.raises(ValueError):
        with debugger.run("task") as run:
            with run.span("boom", kind="tool"):
                raise ValueError("kaboom")
    debugger.close()
    records = _records(tmp_path, "p", run.id)
    span = next(r for r in records if r["type"] == "span")["data"]
    assert span["status"] == "error"
    assert span["error"]["type"] == "ValueError"
    assert span["error"]["message"] == "kaboom"
    end = next(r for r in records if r["type"] == "run_end")["data"]
    assert end["status"] == "error"


def test_exception_info_has_no_locals(tmp_path):
    debugger = Debugger(project="p", storage=tmp_path)
    with pytest.raises(RuntimeError):
        with debugger.run("task") as run:
            local_secret = "do-not-leak"  # noqa: F841
            raise RuntimeError("boom")
    debugger.close()
    text = json.dumps(_records(tmp_path, "p", run.id))
    assert "do-not-leak" not in text


def test_open_span_is_closed_as_incomplete_when_the_run_exits(tmp_path):
    debugger = Debugger(project="p", storage=tmp_path)
    with debugger.run("task") as run:
        span = run.span("never_closed")
        span.set_output({"x": 1})
    debugger.close()
    records = _records(tmp_path, "p", run.id)
    data = next(r for r in records if r["type"] == "span")["data"]
    assert data["status"] == "incomplete"


# -- configuration and failure handling ------------------------------------
def test_project_is_required():
    with pytest.raises(ConfigurationError):
        Debugger(project="")


def test_strict_mode_raises_instrumentation_errors(tmp_path):
    class BrokenSink:
        def write(self, record):
            raise OSError("disk full")

        def close(self):
            return None

    debugger = Debugger(project="p", storage=tmp_path, strict=True, sink=BrokenSink())
    with pytest.raises(InstrumentationError):
        with debugger.run("task"):
            pass


def test_non_strict_mode_reports_instead_of_crashing(tmp_path, capsys):
    class BrokenSink:
        def write(self, record):
            raise OSError("disk full")

        def close(self):
            return None

    debugger = Debugger(project="p", storage=tmp_path, sink=BrokenSink())
    with debugger.run("task"):
        pass  # must not raise
    captured = capsys.readouterr()
    assert "instrumentation error" in captured.err


def test_evaluations_and_events_are_recorded(tmp_path):
    debugger = Debugger(project="p", storage=tmp_path)
    with debugger.run("task") as run:
        with run.span("check", kind="decision") as span:
            span.add_event("checkpoint", {"step": 1})
            run.evaluate("amount_ok", passed=False, details={"expected": 2450})
    debugger.close()
    records = _records(tmp_path, "p", run.id)
    types = [r["type"] for r in records]
    assert "event" in types and "evaluation" in types
    evaluation = next(r for r in records if r["type"] == "evaluation")["data"]
    assert evaluation["passed"] is False
    assert evaluation["run_id"] == run.id
