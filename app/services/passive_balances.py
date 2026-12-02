from dataclasses import dataclass
from datetime import datetime

from app.models import PassiveInvestment, PassiveTransaction
from app.services.ledger import PassiveLedgerTxn, compute_net_balance_by_currency


@dataclass
class CurrencyBalance:
    currency: str
    cost_basis_native: float
    gain_loss_pct: float | None
    gain_loss_updated_at: datetime | None

    @property
    def market_value_native(self) -> float:
        if self.gain_loss_pct is None:
            return self.cost_basis_native
        return self.cost_basis_native * (1 + self.gain_loss_pct / 100)

    @property
    def unrealized_gain_native(self) -> float:
        return self.market_value_native - self.cost_basis_native

    @property
    def has_reported_gain_loss(self) -> bool:
        return self.gain_loss_pct is not None


def compute_currency_balances(
    investment: PassiveInvestment, transactions: list[PassiveTransaction]
) -> list[CurrencyBalance]:
    """One balance per currency the investment has transactions in,
    ordered by currency code.
    """
    cost_basis_by_currency = compute_net_balance_by_currency(
        [
            PassiveLedgerTxn(date=t.date, type=t.type, amount_native=t.amount_native, currency=t.currency)
            for t in transactions
        ]
    )
    reported_by_currency = {row.currency: row for row in investment.gain_loss_by_currency}
    balances = []
    for currency in sorted(cost_basis_by_currency):
        reported = reported_by_currency.get(currency)
        balances.append(
            CurrencyBalance(
                currency=currency,
                cost_basis_native=cost_basis_by_currency[currency],
                gain_loss_pct=reported.gain_loss_pct if reported else None,
                gain_loss_updated_at=reported.gain_loss_updated_at if reported else None,
            )
        )
    return balances
