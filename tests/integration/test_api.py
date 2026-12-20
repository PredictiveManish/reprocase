"""HTTP surface: ingest, read, analyse, replay, regression."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reprocase_core.storage import SqliteStore
from reprocase_server.app import create_app
from reprocase_server.targets import Target, TargetRegistry
from tests.conftest import PYTHONPATH_ENTRIES


@pytest.fixture()
def client(tmp_path, capture):
    traces = capture("wrong_transaction")
    registry = TargetRegistry()
    registry.register(
        Target("refund-agent", "refund_agent.agent", "run_refund_agent", "refund_agent.tools:build_tools")
    )
    app = create_app(
        SqliteStore(":memory:"),
        targets=registry,
        trace_root=str(traces),
        regression_dir=str(tmp_path / "generated"),
        replay_dir=str(tmp_path / "replays"),
        pythonpath=PYTHONPATH_ENTRIES,
    )
    with TestClient(app) as test_client:
        test_client.traces = traces  # type: ignore[attr-defined]
        yield test_client


def test_health_and_targets(client):
    assert client.get("/api/health").json()["status"] == "ok"
    targets = client.get("/api/targets").json()
    assert targets[0]["project"] == "refund-agent"


def test_ingest_then_list_runs(client):
    response = client.post("/api/ingest", json={"path": str(client.traces)})
    assert response.status_code == 200
    body = response.json()
    assert body["analyzed"] and not body["errors"]
    runs = client.get("/api/runs").json()["runs"]
    assert len(runs) == 1 and runs[0]["failure_count"] > 0


def test_run_detail_has_a_tree_and_a_diagnosis(client):
    client.post("/api/ingest", json={"path": str(client.traces)})
    run_id = client.get("/api/runs").json()["runs"][0]["id"]
    detail = client.get(f"/api/runs/{run_id}").json()
    assert detail["tree"][0]["span"]["name"] == "refund_agent"
    assert len(detail["tree"][0]["children"]) >= 3
    assert detail["diagnosis"]["primary_cause"]["operation"] == "lookup_transaction"
    assert detail["failures"][0]["evidence_ids"]


def test_unknown_run_is_404(client):
    assert client.get("/api/runs/run_missing").status_code == 404


def test_mocked_replay_endpoint(client):
    client.post("/api/ingest", json={"path": str(client.traces)})
    run_id = client.get("/api/runs").json()["runs"][0]["id"]
    body = client.post(f"/api/runs/{run_id}/replay", json={"mode": "mocked"}).json()
    assert body["is_reproduction"] is True
    assert body["reproduced"] is True
    assert body["session"]["divergences"] == []


def test_recorded_replay_is_labelled_as_such(client):
    client.post("/api/ingest", json={"path": str(client.traces)})
    run_id = client.get("/api/runs").json()["runs"][0]["id"]
    body = client.post(f"/api/runs/{run_id}/replay", json={"mode": "recorded"}).json()
    assert body["is_reproduction"] is False
    assert body["reproduced"] is None


def test_regression_draft_then_approve_then_verify(client):
    client.post("/api/ingest", json={"path": str(client.traces)})
    run_id = client.get("/api/runs").json()["runs"][0]["id"]
    failure_id = client.get(f"/api/runs/{run_id}").json()["failures"][0]["id"]

    generated = client.post(f"/api/failures/{failure_id}/regression").json()["test"]
    assert generated["status"] == "draft"

    blocked = client.post(f"/api/regression/{generated['id']}/run", json={})
    assert blocked.status_code == 409, "a draft test must not run"

    assert client.post(f"/api/regression/{generated['id']}/approve", json={"approved_by": "ci"}).status_code == 200
    verified = client.post(f"/api/regression/{generated['id']}/verify", json={}).json()["test"]
    notes = [r["note"] for r in verified["results"]]
    assert "faulty build" in notes and "fixed build" in notes
    assert verified["results"][0]["passed"] is False
    assert verified["results"][1]["passed"] is True

    diagnosis = client.get(f"/api/runs/{run_id}/diagnosis").json()
    assert diagnosis["cause_status"] == "confirmed"


def test_dashboard_is_served(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "REPROCASE" in page.text


def test_openapi_is_documented(client):
    schema = client.get("/openapi.json").json()
    assert "/api/runs/{run_id}/replay" in schema["paths"]
    assert schema["info"]["title"] == "Reprocase"
