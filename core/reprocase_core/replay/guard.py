"""The side-effect guard for live replay.

Mocked replay never calls a real tool: the agent is handed a provider that
serves recorded responses. Live replay does call real tools, so every operation
that can change the outside world must be approved explicitly, by name, before
it runs. There is no wildcard and no default-allow.
"""

from __future__ import annotations

from typing import Any

from ..models import RunContract


class ReplayApprovalRequired(Exception):
    """A live replay tried to run a side-effecting operation without approval."""

    def __init__(self, operation: str, approved: list[str]) -> None:
        super().__init__(
            f"live replay refused: {operation!r} can change external state and was not approved. "
            f"Approved operations: {approved or 'none'}. "
            "Approve it explicitly with ReplayPolicy(allow_side_effects=True, "
            f"approved_tools=[...{operation!r}...]) if you intend to repeat the effect."
        )
        self.operation = operation
        self.approved = approved


class GatedTools:
    """Wraps real tools and refuses unapproved side-effecting calls.

    Any attribute that is not a known side-effecting operation is passed
    straight through, so a live replay behaves like the real application except
    where it matters.
    """

    def __init__(
        self,
        inner: Any,
        *,
        side_effect_operations: set[str],
        approved_tools: set[str],
        audit: list[dict[str, Any]] | None = None,
    ) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_side_effects", set(side_effect_operations))
        object.__setattr__(self, "_approved", set(approved_tools))
        object.__setattr__(self, "_audit", audit if audit is not None else [])

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        target = getattr(object.__getattribute__(self, "_inner"), name)
        side_effects: set[str] = object.__getattribute__(self, "_side_effects")
        approved: set[str] = object.__getattribute__(self, "_approved")
        audit: list[dict[str, Any]] = object.__getattribute__(self, "_audit")

        if name not in side_effects:
            return target

        def guarded(*args: Any, **kwargs: Any) -> Any:
            if name not in approved:
                raise ReplayApprovalRequired(name, sorted(approved))
            audit.append({"operation": name, "args": kwargs or list(args)})
            return target(*args, **kwargs)

        return guarded

    @property
    def audit(self) -> list[dict[str, Any]]:
        return object.__getattribute__(self, "_audit")


def approval_policy(contract: RunContract | None, approved_tools: list[str] | None) -> dict[str, Any]:
    return {
        "allow_side_effects": bool(approved_tools),
        "approved_tools": list(approved_tools or []),
        "side_effect_operations": sorted(
            t.name for t in (contract.tools if contract else []) if t.side_effects
        ),
    }


__all__ = ["GatedTools", "ReplayApprovalRequired", "approval_policy"]
