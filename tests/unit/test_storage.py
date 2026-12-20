"""Ingest, storage round-trip, schema versioning and reconstruction."""

from __future__ import annotations

import json

import pytest

from reprocase import Debugger
from reprocase_core.models import RunStatus, SpanStatus
from reprocase_core.reconstruction import build_graph
from reprocase_core.storage import IngestError, SqliteStore, ingest_directory, ingest_trace_file


def _write_trace(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def _minimal_records(run_id="run_test", with_end=True, schema_version=1):
    records = [
        {
            "schema_version": schema_version,
            "type": "run_start",
            "run_id": run_id,
            "project": "p",
            "seq": 1,
            "data": {"id": run_id, "task": "t", "started_at": "2026-01-01T00:00:00+00:00"},
        },
        {
            "schema_version": schema_version,
            "type": "span",
            "run_id": run_id,
            "project": "p",
            "seq": 2,
            "data": {
                "id": "sp_a",
                "run_id": run_id,
                "name": "lookup",
                "kind": "tool",
                "status": "ok",
                "started_at": "2026-01-01T00:00:00.100000+00:00",
                "ended_at": "2026-01-01T00:00:00.200000+00:00",
                "duration_ms": 100.0,
            },
        },
    ]
    if with_end:
        records.append(
            {
                "schema_version": schema_version,
                "type": "run_end",
                "run_id": run_id,
                "project": "p",
                "seq": 3,
                "data": {
                    "id": run_id,
                    "status": "ok",
                    "ended_at": "2026-01-01T00:00:00.300000+00:00",
                    "duration_ms": 300.0,
                },
            }
        )
    return records


def test_round_trip(tmp_path, store):
    path = _write_trace(tmp_path / "p" / "run_test.jsonl", _minimal_records())
    result = ingest_trace_file(path, store)
    assert result.span_count == 1
    run = store.get_run("run_test")
    assert run is not None and run.task == "t"
    spans = store.list_spans("run_test")
    assert spans[0].name == "lookup" and spans[0].kind == "tool"
    assert store.list_runs()[0].failure_count == 0


def test_missing_run_end_is_an_incomplete_run_not_a_crash(tmp_path, store):
    path = _write_trace(tmp_path / "p" / "run_x.jsonl", _minimal_records("run_x", with_end=False))
    result = ingest_trace_file(path, store)
    assert store.get_run("run_x").status == RunStatus.INCOMPLETE
    assert any("run_end" in w for w in result.warnings)


def test_newer_schema_version_is_refused(tmp_path, store):
    path = _write_trace(tmp_path / "p" / "run_new.jsonl", _minimal_records("run_new", schema_version=99))
    with pytest.raises(IngestError, match="schema_version"):
        ingest_trace_file(path, store)


def test_missing_run_start_is_refused(tmp_path, store):
    records = [r for r in _minimal_records() if r["type"] != "run_start"]
    path = _write_trace(tmp_path / "p" / "run_bad.jsonl", records)
    with pytest.raises(IngestError, match="run_start"):
        ingest_trace_file(path, store)


def test_one_bad_file_does_not_stop_a_directory(tmp_path, store):
    _write_trace(tmp_path / "p" / "good.jsonl", _minimal_records("run_good"))
    _write_trace(tmp_path / "p" / "bad.jsonl", [{"type": "span", "run_id": "x", "data": {}}])
    report = ingest_directory(tmp_path, store)
    assert len(report.results) == 1
    assert len(report.errors) == 1


def test_unknown_fields_are_preserved(tmp_path, store):
    records = _minimal_records("run_f")
    records[1]["data"]["attributes"] = {"future_field": {"nested": [1, 2]}}
    path = _write_trace(tmp_path / "p" / "run_f.jsonl", records)
    ingest_trace_file(path, store)
    assert store.list_spans("run_f")[0].attributes["future_field"]["nested"] == [1, 2]


# -- reconstruction --
def test_orphan_span_is_kept_and_flagged(tmp_path, store):
    records = _minimal_records("run_orphan")
    records.insert(
        2,
        {
            "schema_version": 1,
            "type": "span",
            "run_id": "run_orphan",
            "project": "p",
            "seq": 3,
            "data": {
                "id": "sp_b",
                "run_id": "run_orphan",
                "name": "orphan",
                "kind": "tool",
                "status": "ok",
                "parent_span_id": "sp_missing",
                "started_at": "2026-01-01T00:00:00.150000+00:00",
            },
        },
    )
    path = _write_trace(tmp_path / "p" / "run_orphan.jsonl", records)
    ingest_trace_file(path, store)
    run = store.get_run("run_orphan")
    graph = build_graph(run, store.list_spans("run_orphan"))
    assert "sp_b" in graph.orphans
    assert any("sp_missing" in w for w in graph.warnings)
    assert len(graph.flat) == 2, "the orphan is kept, not dropped"


def test_parent_cycle_is_broken_deterministically():
    from reprocase_core.models import Run, Span

    run = Run(id="r", project_id="p", task="t", started_at="2026-01-01T00:00:00Z")
    a = Span(id="a", run_id="r", name="a", started_at="2026-01-01T00:00:00Z", seq=1, parent_span_id="b")
    b = Span(id="b", run_id="r", name="b", started_at="2026-01-01T00:00:01Z", seq=2, parent_span_id="a")
    graph = build_graph(run, [a, b])
    assert any("cycle" in w for w in graph.warnings)
    assert len(graph.roots) >= 1


def test_timeline_order_follows_start_not_record_order(tmp_path, store):
    """A parent span closes last; the timeline must still show it first."""
    records = _minimal_records("run_order")
    records.insert(
        1,
        {
            "schema_version": 1,
            "type": "span",
            "run_id": "run_order",
            "project": "p",
            "seq": 9,  # written last
            "data": {
                "id": "sp_root",
                "run_id": "run_order",
                "name": "root",
                "kind": "agent",
                "status": "ok",
                "started_at": "2026-01-01T00:00:00.050000+00:00",
            },
        },
    )
    path = _write_trace(tmp_path / "p" / "run_order.jsonl", records)
    ingest_trace_file(path, store)
    run = store.get_run("run_order")
    graph = build_graph(run, store.list_spans("run_order"))
    assert [graph.span(i).name for i in graph.order] == ["root", "lookup"]


def test_declared_dependencies_are_upstream():
    from reprocase_core.models import Run, Span

    run = Run(id="r", project_id="p", task="t", started_at="2026-01-01T00:00:00Z")
    a = Span(id="a", run_id="r", name="a", started_at="2026-01-01T00:00:00Z", seq=1)
    b = Span(id="b", run_id="r", name="b", started_at="2026-01-01T00:00:01Z", seq=2, depends_on=["a"])
    c = Span(id="c", run_id="r", name="c", started_at="2026-01-01T00:00:02Z", seq=3, depends_on=["b"])
    graph = build_graph(run, [a, b, c])
    assert graph.causal_relation("a", "c") == "dependency"
    assert graph.causal_relation("c", "a") is None
    assert graph.causal_relation("b", "b") == "same"


def test_analysis_does_not_touch_trace_records(tmp_path, store, capture, pipeline):
    directory = capture("wrong_transaction")
    trace_file = next(directory.rglob("*.jsonl"))
    before = trace_file.read_bytes()
    pipeline.ingest_and_analyze_directory(directory)
    assert trace_file.read_bytes() == before


def test_span_status_enum_survives_round_trip(tmp_path, store):
    path = _write_trace(tmp_path / "p" / "run_s.jsonl", _minimal_records("run_s"))
    ingest_trace_file(path, store)
    assert store.list_spans("run_s")[0].status == SpanStatus.OK
