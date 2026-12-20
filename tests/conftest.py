"""Shared test setup.

The repo is a monorepo without an install step in CI: every package is put on
``sys.path`` here so tests run against the working tree, exactly as a developer
would run them.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for relative in (".", "sdk/python", "core", "server", "examples"):
    path = str(ROOT / relative)
    if path not in sys.path:
        sys.path.insert(0, path)

from reprocase import Debugger  # noqa: E402
from reprocase_core.pipeline import AnalysisPipeline  # noqa: E402
from reprocase_core.storage import SqliteStore  # noqa: E402
from refund_agent.agent import run_refund_agent  # noqa: E402

TASK = "Process refund for transaction 103"


@pytest.fixture()
def store() -> SqliteStore:
    return SqliteStore(":memory:")


@pytest.fixture()
def pipeline(store: SqliteStore) -> AnalysisPipeline:
    return AnalysisPipeline(store)


@pytest.fixture()
def capture(tmp_path):
    """Run the sample agent for a scenario and return the trace directory."""

    def _capture(scenario: str = "none", variant: str | None = None, task: str = TASK) -> Path:
        directory = tmp_path / f"traces_{scenario}_{variant or 'default'}"
        directory.mkdir(parents=True, exist_ok=True)
        debugger = Debugger(project="refund-agent", storage=directory)
        try:
            run_refund_agent(task, debugger=debugger, scenario=scenario, variant=variant)
        except Exception:
            pass  # a crashed run is a valid observation
        finally:
            debugger.close()
        return directory

    return _capture


@pytest.fixture()
def analyzed(pipeline, capture):
    """Ingest + analyse one scenario and return the analysis bundle."""

    def _analyzed(scenario: str = "none", variant: str | None = None):
        directory = capture(scenario, variant)
        bundles = pipeline.ingest_and_analyze_directory(directory)
        assert len(bundles) == 1, f"expected one run, got {len(bundles)}"
        return bundles[0]

    return _analyzed


PYTHONPATH_ENTRIES = [str(ROOT / p) for p in ("sdk/python", "core", "server", "examples")]
