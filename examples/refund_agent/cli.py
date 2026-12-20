"""Run one refund-agent scenario and write a trace file.

    python -m refund_agent.cli --scenario wrong_transaction --storage ./agent_runs

Exits 1 if the agent raised, 0 otherwise. The trace is written either way.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from reprocase import Debugger

from .agent import run_refund_agent
from .contract import TASK
from .scenarios import SCENARIO_BY_NAME, SCENARIOS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the sample refund agent.")
    parser.add_argument(
        "--scenario",
        default="none",
        choices=sorted(SCENARIO_BY_NAME),
        help="which injected failure to reproduce",
    )
    parser.add_argument("--storage", default="./agent_runs", help="trace directory")
    parser.add_argument("--variant", default=None, choices=["v1", "v2"], help="agent variant")
    parser.add_argument("--task", default=TASK, help="task text")
    parser.add_argument(
        "--list", action="store_true", help="list the available scenarios and exit"
    )
    args = parser.parse_args(argv)

    if args.list:
        for scenario in SCENARIOS:
            print(f"{scenario.name:26s} {scenario.summary}")
        return 0

    debugger = Debugger(project="refund-agent", storage=args.storage, agent_version="refund-agent/1.0")
    exit_code = 0
    try:
        result = run_refund_agent(
            args.task, debugger=debugger, scenario=args.scenario, variant=args.variant
        )
        print(json.dumps(result, indent=2, default=str))
    except Exception as exc:  # the failure is the point of the scenario
        exit_code = 1
        print(f"agent raised {type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        debugger.close()

    storage = Path(args.storage) / "refund-agent"
    traces = sorted(storage.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    if traces:
        print(f"trace: {traces[-1]}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
