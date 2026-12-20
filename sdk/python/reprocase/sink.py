"""Record sinks.

The SDK's only job is to write an append-only, schema-versioned trace file.
It knows nothing about databases, the analysis engine or the API server. That
separation is what lets a team adopt the SDK without adopting the backend.

File layout::

    <storage>/<project>/<run_id>.jsonl

One JSON object per line, flushed after every write so that a crashed process
still leaves a readable trace up to the point of failure.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Protocol


class Sink(Protocol):
    def write(self, record: dict[str, Any]) -> None: ...

    def close(self) -> None: ...


class NullSink:
    """Discards everything. Used for ``Debugger(enabled=False)``."""

    def write(self, record: dict[str, Any]) -> None:  # noqa: D102
        return None

    def close(self) -> None:  # noqa: D102
        return None


class JsonlSink:
    """Append-only JSONL sink with one open handle per run."""

    def __init__(self, root: str | os.PathLike[str], *, fsync: bool = False) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._fsync = fsync
        self._lock = threading.Lock()
        self._handles: dict[str, Any] = {}

    def path_for(self, project: str, run_id: str) -> Path:
        safe_project = "".join(c if c.isalnum() or c in "-_." else "_" for c in project)
        return self.root / safe_project / f"{run_id}.jsonl"

    def write(self, record: dict[str, Any]) -> None:
        project = record.get("project", "default")
        run_id = record["run_id"]
        line = json.dumps(record, default=str, ensure_ascii=False)
        with self._lock:
            handle = self._handles.get(run_id)
            if handle is None:
                path = self.path_for(project, run_id)
                path.parent.mkdir(parents=True, exist_ok=True)
                handle = path.open("a", encoding="utf-8")
                self._handles[run_id] = handle
            handle.write(line + "\n")
            handle.flush()
            if self._fsync:
                os.fsync(handle.fileno())

    def close(self) -> None:
        with self._lock:
            for handle in self._handles.values():
                try:
                    handle.close()
                except Exception:  # pragma: no cover - defensive
                    pass
            self._handles.clear()


def report_instrumentation_error(message: str, exc: BaseException | None = None) -> None:
    """Report an SDK failure without raising.

    Instrumentation errors are never silent: they go to stderr so that a
    developer can see that a trace is incomplete.
    """
    detail = f"{type(exc).__name__}: {exc}" if exc is not None else ""
    print(f"[reprocase] instrumentation error: {message} {detail}".rstrip(), file=sys.stderr)
