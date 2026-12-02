from sqlalchemy.orm import Session

from app.models import PassiveInvestment, PassiveRecurringDeposit, PassiveTransaction
from app.schemas.passive import (
    PassiveCurrencyBalance,
    PassiveInvestmentDetail,
    PassiveRecurringDepositInfo,
    PassiveTransactionRow,
)
from app.services.passive_balances import CurrencyBalance, compute_currency_balances
from app.services.price_service import fetch_fx_rate_to_chf
from app.services.recurring import materialize_due_recurring_deposits


def compute_passive_investment_detail(db: Session, investment_id: int, user_id: str) -> PassiveInvestmentDetail | None:
    investment = (
        db.query(PassiveInvestment)
        .filter(PassiveInvestment.id == investment_id, PassiveInvestment.user_id == user_id)
        .first()
    )
    if investment is None:
        return None

    # Ownership already confirmed above, so this can only ever touch the
    # one investment the caller is authorized for.
    materialize_due_recurring_deposits(db, passive_investment_id=investment_id)

    return _build_detail(db, investment)


def _build_detail(db: Session, investment: PassiveInvestment) -> PassiveInvestmentDetail:
    txns = _load_transactions(db, investment.id)
    balances = [_to_currency_balance_out(b) for b in compute_currency_balances(investment, txns)]
    return PassiveInvestmentDetail(
        id=investment.id,
        name=investment.name,
        type=investment.type,
        currency=investment.currency,
        cost_basis_chf=_sum_chf(balances, "cost_basis_chf"),
        market_value_chf=_sum_chf(balances, "market_value_chf"),
        unrealized_gain_chf=_sum_chf(balances, "unrealized_gain_chf"),
        balances=balances,
        notes=investment.notes,
        transactions=[_to_transaction_row(t) for t in txns],
        recurring_deposit=_load_recurring_deposit_info(db, investment.id),
    )


def _load_transactions(db: Session, investment_id: int) -> list[PassiveTransaction]:
    return (
        db.query(PassiveTransaction)
        .filter(PassiveTransaction.passive_investment_id == investment_id)
        .order_by(PassiveTransaction.date.asc(), PassiveTransaction.id.asc())
        .all()
    )


def _to_transaction_row(t: PassiveTransaction) -> PassiveTransactionRow:
    return PassiveTransactionRow(
        id=t.id, date=t.date, type=t.type, currency=t.currency, amount_native=t.amount_native, notes=t.notes
    )


def _load_recurring_deposit_info(db: Session, investment_id: int) -> PassiveRecurringDepositInfo | None:
    rule = (
        db.query(PassiveRecurringDeposit)
        .filter(PassiveRecurringDeposit.passive_investment_id == investment_id)
        .first()
    )
    if rule is None:
        return None
    return PassiveRecurringDepositInfo(
        id=rule.id,
        currency=rule.currency,
        amount_native=rule.amount_native,
        start_date=rule.start_date,
        frequency=rule.frequency,
        end_date=rule.end_date,
        notes=rule.notes,
    )


def _sum_chf(balances: list[PassiveCurrencyBalance], field: str) -> float:
    return sum(getattr(b, field) for b in balances if getattr(b, field) is not None)


def _to_currency_balance_out(balance: CurrencyBalance) -> PassiveCurrencyBalance:
    out = PassiveCurrencyBalance(
        currency=balance.currency,
        cost_basis_native=balance.cost_basis_native,
        market_value_native=balance.market_value_native,
        unrealized_gain_native=balance.unrealized_gain_native,
        gain_loss_pct=balance.gain_loss_pct,
        gain_loss_updated_at=balance.gain_loss_updated_at,
    )
    try:
        fx_rate = fetch_fx_rate_to_chf(balance.currency)
    except Exception as exc:  # noqa: BLE001 — never throws; this currency's CHF fields stay None
        out.fx_error = str(exc)
        return out
    out.fx_rate_to_chf = fx_rate
    out.cost_basis_chf = balance.cost_basis_native * fx_rate
    out.market_value_chf = balance.market_value_native * fx_rate
    out.unrealized_gain_chf = out.market_value_chf - out.cost_basis_chf
    return out
