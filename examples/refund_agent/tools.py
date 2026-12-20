"""Tool layer for the refund agent.

Every tool is a plain Python function behind a small class, so the same
call sites work with the real implementation, with :class:`reprocase.MockedTools`
during replay, and with a deterministic fixture in a generated regression test.

Faults are injected here (not in the agent) for the three tool-level scenarios:
timeout, malformed response and invalid eligibility payload.
"""

from __future__ import annotations

from typing import Any

from .db import get_transaction, net_refund_amount


class ToolError(Exception):
    retryable = False


class ToolTimeout(ToolError):
    retryable = True

    def __init__(self, message: str = "transaction service timed out") -> None:
        super().__init__(message)


class ToolResponseInvalid(ToolError):
    """The tool answered, but not in the shape the agent needs."""


#: Which fault each scenario injects into the tool layer.
TOOL_FAULTS = {
    "tool_timeout": "timeout",
    "malformed_response": "malformed",
    "invalid_eligibility": "invalid_eligibility",
}


class RealTools:
    """Simulated backend. Deterministic; no network, no sleeps."""

    def __init__(self, fault: str | None = None) -> None:
        self.fault = fault
        self._refund_counter = 0
        self._timeout_served = False
        self.call_log: list[tuple[str, dict[str, Any]]] = []

    # -- tools -
    def lookup_transaction(self, transaction_id: str) -> dict[str, Any]:
        self.call_log.append(("lookup_transaction", {"transaction_id": transaction_id}))
        if self.fault == "timeout" and not self._timeout_served:
            # A transient failure: the retry path can succeed.
            self._timeout_served = True
            raise ToolTimeout("transaction service timed out after 2000ms")
        if self.fault == "malformed":
            # Wrong field names and a string amount: what a schema change or a
            # bad gateway looks like to the agent.
            return {"txn": transaction_id, "amt": "2500", "state": "settled"}
        record = get_transaction(str(transaction_id))
        if record is None:
            return {"ok": False, "error": f"transaction {transaction_id} not found"}
        return record

    def check_eligibility(self, transaction_id: str, amount: Any) -> dict[str, Any]:
        self.call_log.append(
            ("check_eligibility", {"transaction_id": transaction_id, "amount": amount})
        )
        if self.fault == "invalid_eligibility":
            # A string where a boolean is expected.
            return {"eligible": "maybe", "reason": "manual review required"}
        record = get_transaction(str(transaction_id))
        if record is None:
            return {"eligible": False, "reason": "unknown transaction"}
        if record["already_refunded"]:
            return {"eligible": False, "reason": "transaction already refunded"}
        if record["status"] != "settled":
            return {"eligible": False, "reason": f"transaction is {record['status']}"}
        if not record["refundable"]:
            return {"eligible": False, "reason": "transaction is not refundable"}
        return {"eligible": True, "reason": "within refund window"}

    def process_refund(self, transaction_id: str, amount: Any) -> dict[str, Any]:
        self.call_log.append(
            ("process_refund", {"transaction_id": transaction_id, "amount": amount})
        )
        self._refund_counter += 1
        return {
            "ok": True,
            "refund_id": f"rf_{transaction_id}_{self._refund_counter}",
            "amount": amount,
            "status": "refunded",
        }


def build_tools(scenario: str = "none") -> RealTools:
    """Deterministic offline tools for a scenario. Used by generated tests."""
    return RealTools(fault=TOOL_FAULTS.get(scenario))


__all__ = [
    "RealTools",
    "ToolError",
    "ToolResponseInvalid",
    "ToolTimeout",
    "build_tools",
    "net_refund_amount",
    "TOOL_FAULTS",
]
