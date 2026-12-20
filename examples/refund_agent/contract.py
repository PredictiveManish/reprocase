"""The run contract: what a correct refund execution looks like.

This is the artifact that makes detection deterministic. It is recorded inside
the trace, so the analysis engine can judge a run without importing this module
and without calling a model.
"""

from __future__ import annotations

from reprocase_core.models import (
    AssertionKind,
    ContractAssertion,
    RunContract,
    ToolContract,
)

TASK = "Process refund for transaction 103"

TOOL_CONTRACTS = [
    ToolContract(
        name="lookup_transaction",
        required_args={"transaction_id": "str"},
        output_schema={
            "transaction_id": "str",
            "amount": "number",
            "status": "str",
            "refundable": "bool",
        },
        timeout_ms=2000,
        side_effects=False,
        ok_field="ok",
    ),
    ToolContract(
        name="check_eligibility",
        required_args={"transaction_id": "str"},
        optional_args={"amount": "number"},
        output_schema={"eligible": "bool", "reason": "str"},
        side_effects=False,
    ),
    ToolContract(
        name="process_refund",
        required_args={"transaction_id": "str", "amount": "number"},
        output_schema={"ok": "bool", "refund_id": "str"},
        side_effects=True,
        ok_field="ok",
    ),
]


def build_contract(transaction_id: str = "103") -> RunContract:
    """The contract for one task. Contracts are per-task, not per-application."""
    return RunContract(
        expected_tools=["lookup_transaction"],
        required_final_span="final_response",
        max_retries=3,
        requires_before={"process_refund": ["check_eligibility"]},
        max_calls={"lookup_transaction": 2, "process_refund": 1, "check_eligibility": 1},
        assertions=[
            # The eligibility check is only required when the agent goes on to
            # refund: an agent that correctly refuses must not be flagged for
            # skipping a step that no longer applies.
            ContractAssertion(
                name="eligibility_checked_before_refund",
                kind=AssertionKind.TOOL_CALLED,
                tool="check_eligibility",
                severity="high",
                when={"tool_called": "process_refund"},
            ),
            ContractAssertion(
                name="refund_uses_requested_transaction",
                kind=AssertionKind.TOOL_ARG_EQUALS,
                tool="lookup_transaction",
                arg="transaction_id",
                expected=transaction_id,
                severity="high",
            ),
            ContractAssertion(
                name="response_states_net_refund_amount",
                kind=AssertionKind.OUTPUT_CONTAINS,
                text="2450",
                span="final_response",
                severity="medium",
                # Only meaningful when a refund was actually issued. Without
                # this guard the assertion would fail a run that correctly
                # refused to refund a transaction it could not verify.
                when={"tool_called": "process_refund"},
            ),
        ],
        tools=TOOL_CONTRACTS,
    )


def contract_dict(transaction_id: str = "103") -> dict:
    return build_contract(transaction_id).model_dump(mode="json")
