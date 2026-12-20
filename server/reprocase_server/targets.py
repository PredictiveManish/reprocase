"""Replay target registry.

The API server must never import a module named in an HTTP request: that is
remote code execution. Targets are registered up front, from configuration, and
a request may only name a project that is already registered.
"""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class Target:
    project: str
    agent_module: str
    agent_entry: str
    tools_factory: str | None = None

    def resolve(self) -> tuple[Callable[..., Any], Callable[[str], Any] | None]:
        module = importlib.import_module(self.agent_module)
        entry = getattr(module, self.agent_entry, None)
        if entry is None:
            raise LookupError(f"{self.agent_module}.{self.agent_entry} does not exist")
        factory = None
        if self.tools_factory:
            mod_name, _, func_name = self.tools_factory.partition(":")
            factory_module = importlib.import_module(mod_name)
            factory = getattr(factory_module, func_name, None)
            if factory is None:
                raise LookupError(f"{mod_name}.{func_name} does not exist")
        return entry, factory


class TargetRegistry:
    def __init__(self) -> None:
        self._targets: dict[str, Target] = {}

    def register(self, target: Target) -> None:
        self._targets[target.project] = target

    def get(self, project: str) -> Target | None:
        return self._targets.get(project)

    def require(self, project: str) -> Target:
        target = self._targets.get(project)
        if target is None:
            raise LookupError(
                f"no replay target registered for project {project!r}. "
                f"Registered: {sorted(self._targets)}. "
                "Targets are registered from configuration, never from a request."
            )
        return target

    def all(self) -> list[Target]:
        return list(self._targets.values())


def _parse(spec: str) -> Target:
    """``project=module:entry|module:factory``"""
    project, _, rest = spec.partition("=")
    agent, _, factory = rest.partition("|")
    module, _, entry = agent.partition(":")
    return Target(
        project=project.strip(),
        agent_module=module.strip(),
        agent_entry=entry.strip(),
        tools_factory=factory.strip() or None,
    )


def load_from_env() -> TargetRegistry:
    registry = TargetRegistry()
    raw = os.environ.get(
        "REPROCASE_TARGETS",
        "refund-agent=refund_agent.agent:run_refund_agent|refund_agent.tools:build_tools",
    )
    for spec in raw.split(","):
        spec = spec.strip()
        if not spec:
            continue
        try:
            registry.register(_parse(spec))
        except Exception:  # pragma: no cover - configuration error is reported by the API
            continue
    return registry


__all__ = ["Target", "TargetRegistry", "load_from_env"]
