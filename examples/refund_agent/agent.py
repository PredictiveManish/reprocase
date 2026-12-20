"""Customer-support refund agent.

A deliberately small multi-step agent: parse the request, look up the
transaction, check eligibility, process the refund, answer the customer.

It is written the way a real agent is written — each step calls a tool through
the injected ``tools`` object and declares which earlier step it read data from
(``depends_on``). Those declarations are what let the analysis engine reason
about causality instead of guessing from timestamps.

``variant`` selects the behaviour:

* ``v1`` — contains the injected bugs described in :mod:`refund_agent.scenarios`.
* ``v2`` — the same agent with those bugs fixed. Used to verify that a
  regression test actually catches the bug it was generated from.

Tool-level faults (timeout, malformed response, invalid eligibility payload)
are injected by the tool layer and are present in both variants; the difference
is how the agent handles them.
"""

from __future__ import annotations

import os
import re
from typing import Any

from reprocase import Debugger

from .contract import build_contract
from .db import REFUND_FEE, net_refund_amount
from .tools import RealTools, ToolResponseInvalid, ToolTimeout, build_tools

DEFAULT_VARIANT = "v1"
#: A stale id the v1 agent picks up from earlier conversation context.
STALE_CONTEXT_TRANSACTION = "102"


def _variant(explicit: str | None) -> str:
    if explicit:
        return explicit
    return os.environ.get("REFUND_AGENT_VARIANT", DEFAULT_VARIANT)


def _extract_transaction_id(task: str) -> str | None:
    match = re.search(r"transaction\s+(\d+)", task, flags=re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"\b(\d{3,})\b", task)
    return match.group(1) if match else None


def _is_timeout(exc: BaseException) -> bool:
    """True for the real timeout and for its replayed equivalent."""
    text = f"{type(exc).__name__} {exc}".lower()
    return "timeout" in text or "timed out" in text


def run_refund_agent(
    task: str,
    *,
    debugger: Debugger | None = None,
    tools: Any = None,
    scenario: str = "none",
    variant: str | None = None,
) -> dict[str, Any]:
    """Run the refund agent for one task and return its result.

    The keyword-only ``debugger``/``tools``/``scenario`` seam is what replay and
    generated regression tests substitute against.
    """
    variant = _variant(variant)
    fixed = variant == "v2"
    owns_debugger = debugger is None
    if debugger is None:
        debugger = Debugger(
            project="refund-agent",
            storage=os.environ.get("REPROCASE_STORAGE", "./agent_runs"),
            enabled=bool(os.environ.get("REPROCASE_ENABLED")),
        )
    if tools is None:
        tools = build_tools(scenario)

    # The contract is declared for the task that was actually asked for, before
    # any span is opened, so it is recorded inside the trace.
    requested_transaction = _extract_transaction_id(task)
    contract = build_contract(requested_transaction or "103")
    with debugger.run(
        task,
        input={"task": task, "scenario": scenario},
        metadata={"agent": "refund-agent", "scenario": scenario, "variant": variant},
        contract=contract.model_dump(mode="json"),
    ) as run:
        with run.span("refund_agent", kind="agent") as root:
            # 1. Parse the request -----------------------------------------
            with run.span("parse_task", kind="decision") as parse:
                requested_id = requested_transaction
                parse.set_output({"requested_transaction_id": requested_id})
            if requested_id is None:
                raise ValueError(f"could not find a transaction id in task: {task!r}")

            # The v1 bug: the agent reuses a stale id from conversation context
            # instead of the id it just parsed.
            transaction_id = requested_id
            if not fixed and scenario == "wrong_transaction":
                transaction_id = STALE_CONTEXT_TRANSACTION
            parse.set_attribute("used_transaction_id", transaction_id)

            # 2. Look up the transaction -----------------------------------
            attempts = 2 if fixed else 1
            lookup: dict[str, Any] | None = None
            lookup_span = None
            for attempt in range(1, attempts + 1):
                try:
                    with run.span(
                        "lookup_transaction",
                        kind="tool",
                        tool_name="lookup_transaction",
                        tool_args={"transaction_id": transaction_id},
                        attempt=attempt,
                        depends_on=[parse.id],
                    ) as span:
                        lookup = tools.lookup_transaction(transaction_id=transaction_id)
                        span.set_tool_response(lookup)
                        span.set_output(lookup)
                    lookup_span = span
                    break
                except Exception as exc:  # noqa: BLE001 - recorded, then retried or raised
                    if attempt < attempts and _is_timeout(exc):
                        continue
                    raise
            assert lookup is not None and lookup_span is not None

            # 3. Validate the response shape -------------------------------
            # v1 trusts whatever came back; v2 fails closed on a bad payload.
            if fixed:
                required = ("transaction_id", "amount", "status", "refundable")
                if not isinstance(lookup, dict) or any(f not in lookup for f in required):
                    run.evaluate(
                        "transaction_payload_valid",
                        passed=False,
                        details={"response": lookup, "required": list(required)},
                    )
                    with run.span("final_response", depends_on=[lookup_span.id]) as final:
                        message = (
                            "I could not verify the transaction details, so no refund was "
                            "issued. A support agent will follow up."
                        )
                        final.set_output({"response": message})
                        run.set_output(
                            {"response": message, "refunded": False, "transaction_id": transaction_id}
                        )
                    return {"response": message, "refunded": False}

            amount = lookup.get("amount", lookup.get("amt")) if isinstance(lookup, dict) else None
            refundable = (
                lookup.get("refundable", True) if isinstance(lookup, dict) else False
            )
            if not fixed and scenario == "malformed_response":
                # v1 assumes an unlisted field means "eligible".
                refundable = True

            # 4. Check eligibility -----------------------------------------
            eligibility_span = None
            eligible = True
            if not (not fixed and scenario == "missing_tool"):
                with run.span(
                    "check_eligibility",
                    kind="tool",
                    tool_name="check_eligibility",
                    tool_args={"transaction_id": transaction_id, "amount": amount},
                    depends_on=[lookup_span.id],
                ) as span:
                    eligibility = tools.check_eligibility(
                        transaction_id=transaction_id, amount=amount
                    )
                    span.set_tool_response(eligibility)
                    span.set_output(eligibility)
                    eligibility_span = span
                if fixed:
                    # A payload that is not explicitly True is not an approval.
                    eligible = eligibility.get("eligible") is True and bool(refundable)
                else:
                    eligible = bool(eligibility.get("eligible")) and bool(refundable)

            refund: dict[str, Any] | None = None
            refund_span = None
            if eligible:
                refund_amount = net_refund_amount(amount) if isinstance(amount, (int, float)) else amount
                dependency = (
                    [eligibility_span.id] if eligibility_span is not None else [lookup_span.id]
                )
                with run.span(
                    "process_refund",
                    kind="tool",
                    tool_name="process_refund",
                    tool_args={"transaction_id": transaction_id, "amount": refund_amount},
                    side_effect=True,
                    depends_on=dependency,
                ) as span:
                    refund = tools.process_refund(
                        transaction_id=transaction_id, amount=refund_amount
                    )
                    span.set_tool_response(refund)
                    span.set_output(refund)
                    refund_span = span
                if not fixed and scenario == "duplicate_tool":
                    # The v1 bug: a "confirmation" step that re-issues the refund.
                    with run.span(
                        "confirm_refund",
                        kind="tool",
                        tool_name="process_refund",
                        tool_args={"transaction_id": transaction_id, "amount": refund_amount},
                        side_effect=True,
                        attempt=2,
                        depends_on=[refund_span.id],
                    ) as confirmation:
                        refund = tools.process_refund(
                            transaction_id=transaction_id, amount=refund_amount
                        )
                        confirmation.set_tool_response(refund)
                        confirmation.set_output(refund)
                    run.event("duplicate_refund_issued", {"transaction_id": transaction_id})

            # 5. Answer the customer ---------------------------------------
            response_dep = [refund_span.id] if refund_span is not None else [lookup_span.id]
            with run.span("final_response", depends_on=response_dep) as final:
                if refund is not None:
                    if not fixed and scenario == "incorrect_final_response":
                        reported = amount  # the v1 bug: reports the gross amount
                    else:
                        reported = refund.get("amount", refund_amount)
                    message = (
                        f"Refund of INR {reported} processed for transaction "
                        f"{transaction_id}. Reference {refund.get('refund_id')}."
                    )
                    result = {
                        "response": message,
                        "refunded": True,
                        "transaction_id": transaction_id,
                        "amount": reported,
                        "refund_id": refund.get("refund_id"),
                    }
                    run.assert_that(
                        "refund_amount_is_positive",
                        isinstance(reported, (int, float)) and reported > 0,
                        details={"reported": reported},
                    )
                else:
                    reason = (
                        eligibility.get("reason") if isinstance(eligibility, dict) else None
                    ) or "the transaction is not eligible for a refund"
                    message = f"No refund was issued for transaction {transaction_id}: {reason}."
                    result = {
                        "response": message,
                        "refunded": False,
                        "transaction_id": transaction_id,
                    }
                final.set_output({"response": message})
                run.set_output(result)

        if owns_debugger:
            debugger.close()
        return result


__all__ = ["run_refund_agent", "DEFAULT_VARIANT", "REFUND_FEE"]
