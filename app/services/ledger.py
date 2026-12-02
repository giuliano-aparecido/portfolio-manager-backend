"""Passive-investment cash ledger — ported from lib/passive/ledger.ts and
extended so each currency is its own independent ledger.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from app.services.fifo import chronological_key


@dataclass
class PassiveLedgerTxn:
    date: datetime
    type: str  # "DEPOSIT" | "WITHDRAWAL"
    amount_native: float
    currency: str
    id: int | None = None


def _group_by_currency(transactions: list[PassiveLedgerTxn]) -> dict[str, list[PassiveLedgerTxn]]:
    grouped: dict[str, list[PassiveLedgerTxn]] = defaultdict(list)
    for t in transactions:
        grouped[t.currency].append(t)
    return grouped


def _signed_amount(t: PassiveLedgerTxn) -> float:
    return t.amount_native if t.type == "DEPOSIT" else -t.amount_native


def compute_net_balance(transactions: list[PassiveLedgerTxn]) -> float:
    """Order-independent and currency-blind: the caller passes one
    currency's transactions. Used for display (rollup/detail cost basis),
    where only the final total matters.
    """
    return sum(_signed_amount(t) for t in transactions)


def compute_net_balance_by_currency(transactions: list[PassiveLedgerTxn]) -> dict[str, float]:
    return {currency: compute_net_balance(txns) for currency, txns in _group_by_currency(transactions).items()}


def validate_cash_ledger_integrity(transactions: list[PassiveLedgerTxn]) -> dict:
    """Order-sensitive — each currency's running balance, in
    `chronological_key` order, must never dip negative, even if the final
    net balance would be non-negative under a different ordering. Currencies
    never cover each other. Rejects a mutation up front rather than
    silently accepting bad data.
    """
    for currency, txns in _group_by_currency(transactions).items():
        result = _validate_single_currency_ledger(currency, txns)
        if not result["valid"]:
            return result
    return {"valid": True}


def _validate_single_currency_ledger(currency: str, transactions: list[PassiveLedgerTxn]) -> dict:
    balance = 0.0
    for t in sorted(transactions, key=chronological_key):
        balance += _signed_amount(t)
        if balance < -1e-9:
            return {
                "valid": False,
                "error": (
                    f"Withdrawal on {t.date.date().isoformat()} would bring the {currency} balance negative "
                    f"({balance:.2f})"
                ),
            }
    return {"valid": True}
