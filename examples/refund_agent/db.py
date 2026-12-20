"""Simulated transaction database. No payment system is contacted."""

from __future__ import annotations

from typing import Any

TRANSACTIONS: dict[str, dict[str, Any]] = {
    "103": {
        "transaction_id": "103",
        "customer": "Asha Menon",
        "amount": 2500,
        "currency": "INR",
        "status": "settled",
        "refundable": True,
        "already_refunded": False,
    },
    "102": {
        "transaction_id": "102",
        "customer": "Rahul Iyer",
        "amount": 1800,
        "currency": "INR",
        "status": "settled",
        "refundable": False,
        "already_refunded": True,
    },
    "101": {
        "transaction_id": "101",
        "customer": "Meera Shah",
        "amount": 5000,
        "currency": "INR",
        "status": "pending",
        "refundable": False,
        "already_refunded": False,
    },
}

#: Flat fee deducted from every refund. The agent must report the net amount.
REFUND_FEE = 50


def get_transaction(transaction_id: str) -> dict[str, Any] | None:
    record = TRANSACTIONS.get(str(transaction_id))
    return dict(record) if record else None


def net_refund_amount(gross: int | float) -> int | float:
    return gross - REFUND_FEE
