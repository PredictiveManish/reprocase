"""Materialise and execute generated regression tests.

A generated test is only evidence if it runs. The runner executes the approved
test in a subprocess so a failing assertion cannot take down the analysis
process, and so the environment is explicit.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ..models import RegressionTest, TestResult, TestStatus


class TestNotApproved(Exception):
    """Raised when a draft test is asked to run. Approval is a human step."""

    __test__ = False


def materialize(test: RegressionTest, directory: str | Path) -> Path:
    """Write an approved test to disk. Drafts are refused."""
    if test.status == TestStatus.REJECTED:
        raise TestNotApproved(f"test {test.id} was rejected and will not be written")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{test.name}.py"
    path.write_text(test.code, encoding="utf-8")
    return path


def run_test(
    test: RegressionTest,
    *,
    directory: str | Path,
    env: dict[str, str] | None = None,
    pythonpath: list[str] | None = None,
    timeout: int = 180,
    agent_variant: str | None = None,
    require_approval: bool = True,
) -> TestResult:
    """Run one test with pytest and capture the outcome."""
    if require_approval and test.status != TestStatus.APPROVED:
        raise TestNotApproved(
            f"test {test.id} is {test.status}; a developer must approve it before it runs"
        )

    path = materialize(test, directory)
    environment = dict(os.environ)
    environment.update(env or {})
    if pythonpath:
        existing = environment.get("PYTHONPATH", "")
        environment["PYTHONPATH"] = os.pathsep.join(pythonpath + ([existing] if existing else []))
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    if agent_variant:
        environment["REFUND_AGENT_VARIANT"] = agent_variant

    started = time.perf_counter()
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", str(path), "-q", "--no-header", "-p", "no:cacheprovider"],
            cwd=str(Path(directory)),
            env=environment,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        exit_code = completed.returncode
        output = (completed.stdout or "") + (completed.stderr or "")
    except subprocess.TimeoutExpired:
        exit_code = -1
        output = f"pytest timed out after {timeout}s"
    duration = round((time.perf_counter() - started) * 1000, 3)

    return TestResult(
        passed=exit_code == 0,
        exit_code=exit_code,
        duration_ms=duration,
        run_at=datetime.now(timezone.utc),
        agent_variant=agent_variant,
        stdout_tail=_tail(output),
    )


def _tail(output: str, limit: int = 4000) -> str:
    text = output.strip()
    return text[-limit:] if len(text) > limit else text


__all__ = ["TestNotApproved", "materialize", "run_test"]
