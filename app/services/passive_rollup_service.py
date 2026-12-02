from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import PassiveInvestment, PassiveTransaction
from app.schemas.passive import PassiveFxError, PassiveInvestmentRollupRow, PassiveRollup
from app.services.concurrency import MAX_FETCH_WORKERS
from app.services.passive_balances import CurrencyBalance, compute_currency_balances
from app.services.price_service import fetch_fx_rate_to_chf
from app.services.recurring import materialize_due_recurring_deposits
from app.services.xirr import CashFlow


def compute_passive_rollup(db: Session, user_id: str | None = None, *, force_refresh: bool = False) -> PassiveRollup:
    return compute_passive_rollup_with_flows(db, user_id, force_refresh=force_refresh)[0]


def compute_passive_rollup_with_flows(
    db: Session, user_id: str | None = None, *, force_refresh: bool = False
) -> tuple[PassiveRollup, list[CashFlow]]:
    """The rollup plus dated CHF cash flows for the combined XIRR: deposits
    negative, withdrawals positive, and each currency's current market
    value as a terminal inflow. The passive ledger stores no historical FX
    rate, so every flow is converted at today's rate - an approximation
    that only matters for non-CHF passive money. Investments dropped for a
    missing FX rate are excluded, as are the currencies with no gain/loss
    entered.
    """
    if user_id:
        materialize_due_recurring_deposits(db, user_id=user_id)

    investments = _load_investments(db, user_id)
    transactions_by_investment = _load_transactions_by_investment(db, investments)
    transaction_currencies = {t.currency for txns in transactions_by_investment.values() for t in txns}
    fx_rate_by_currency, fx_error_by_currency = _fetch_fx_rates(sorted(transaction_currencies), force_refresh)

    rows, flows, affected_investments_by_currency = _collect_rows_and_flows(
        investments, transactions_by_investment, fx_rate_by_currency
    )
    rollup = PassiveRollup(
        rows=rows,
        fx_errors=_build_fx_errors(fx_error_by_currency, affected_investments_by_currency),
        total_cost_basis_chf=sum(r.cost_basis_chf for r in rows),
        total_market_value_chf=sum(r.market_value_chf for r in rows),
        total_unrealized_gain_chf=sum(r.unrealized_gain_chf for r in rows),
    )
    return rollup, flows


def _load_investments(db: Session, user_id: str | None) -> list[PassiveInvestment]:
    query = db.query(PassiveInvestment).order_by(PassiveInvestment.name.asc())
    if user_id:
        query = query.filter(PassiveInvestment.user_id == user_id)
    return query.all()


def _load_transactions_by_investment(
    db: Session, investments: list[PassiveInvestment]
) -> dict[int, list[PassiveTransaction]]:
    """Bulk-queried and grouped in Python rather than relying on
    inv.transactions' lazy load per investment - matches
    portfolio_rollup_service.py's approach, avoiding an extra SELECT per
    investment.
    """
    txn_query = db.query(PassiveTransaction)
    if investments:
        txn_query = txn_query.filter(
            PassiveTransaction.passive_investment_id.in_([inv.id for inv in investments])
        )
    transactions_by_investment: dict[int, list[PassiveTransaction]] = defaultdict(list)
    for t in txn_query.all():
        transactions_by_investment[t.passive_investment_id].append(t)
    return transactions_by_investment


def _collect_rows_and_flows(
    investments: list[PassiveInvestment],
    transactions_by_investment: dict[int, list[PassiveTransaction]],
    fx_rate_by_currency: dict[str, float],
) -> tuple[list[PassiveInvestmentRollupRow], list[CashFlow], dict[str, list[str]]]:
    """The third element is built from the investments actually dropped, so the
    reported list is exactly which rows are missing from the totals - not just
    which currencies failed.
    """
    affected_investments_by_currency: dict[str, list[str]] = defaultdict(list)
    rows: list[PassiveInvestmentRollupRow] = []
    flows: list[CashFlow] = []
    now = datetime.now(timezone.utc)
    for inv in investments:
        transactions = transactions_by_investment[inv.id]
        balances = compute_currency_balances(inv, transactions)
        currencies_without_fx = [b.currency for b in balances if b.currency not in fx_rate_by_currency]
        if currencies_without_fx:
            _record_missing_fx(affected_investments_by_currency, inv.name, currencies_without_fx)
            continue
        rows.append(_build_row(inv, balances, fx_rate_by_currency))
        flows.extend(_xirr_flows(transactions, balances, fx_rate_by_currency, now))
    return rows, flows, affected_investments_by_currency


def _record_missing_fx(
    affected_investments_by_currency: dict[str, list[str]], investment_name: str, currencies: list[str]
) -> None:
    for currency in currencies:
        affected_investments_by_currency[currency].append(investment_name)


def _build_fx_errors(
    fx_error_by_currency: dict[str, str], affected_investments_by_currency: dict[str, list[str]]
) -> list[PassiveFxError]:
    return [
        PassiveFxError(currency=ccy, error=error, affected_investments=affected_investments_by_currency[ccy])
        for ccy, error in fx_error_by_currency.items()
    ]


def _fetch_fx_rates(currencies: list[str], force_refresh: bool) -> tuple[dict[str, float], dict[str, str]]:
    rate_by_currency: dict[str, float] = {}
    error_by_currency: dict[str, str] = {}
    if not currencies:
        return rate_by_currency, error_by_currency

    with ThreadPoolExecutor(max_workers=min(len(currencies), MAX_FETCH_WORKERS)) as pool:
        for ccy, rate, error in pool.map(lambda ccy: _fetch_fx_outcome(ccy, force_refresh), currencies):
            if rate is not None:
                rate_by_currency[ccy] = rate
            else:
                error_by_currency[ccy] = error
    return rate_by_currency, error_by_currency


def _fetch_fx_outcome(currency: str, force_refresh: bool) -> tuple[str, float | None, str | None]:
    try:
        return currency, fetch_fx_rate_to_chf(currency, force_refresh=force_refresh), None
    except Exception as exc:  # noqa: BLE001
        return currency, None, str(exc)


def _build_row(
    inv: PassiveInvestment, balances: list[CurrencyBalance], fx_rate_by_currency: dict[str, float]
) -> PassiveInvestmentRollupRow:
    cost_basis_chf = sum(b.cost_basis_native * fx_rate_by_currency[b.currency] for b in balances)
    market_value_chf = sum(b.market_value_native * fx_rate_by_currency[b.currency] for b in balances)
    return PassiveInvestmentRollupRow(
        id=inv.id,
        name=inv.name,
        type=inv.type,
        currency=inv.currency,
        currencies=[b.currency for b in balances],
        cost_basis_chf=cost_basis_chf,
        market_value_chf=market_value_chf,
        unrealized_gain_chf=market_value_chf - cost_basis_chf,
        notes=inv.notes,
    )


def _xirr_flows(
    transactions: list[PassiveTransaction],
    balances: list[CurrencyBalance],
    fx_rate_by_currency: dict[str, float],
    terminal_date: datetime,
) -> list[CashFlow]:
    """Without an entered gain/loss, a currency's market value is just cost
    basis (a flat 0%) - feeding that into XIRR would pass an unknown off as
    a measured return, so such currencies stay out of it.
    """
    flows: list[CashFlow] = []
    for balance in balances:
        if balance.has_reported_gain_loss:
            flows.extend(_currency_flows(transactions, balance, fx_rate_by_currency[balance.currency], terminal_date))
    return flows


def _currency_flows(
    transactions: list[PassiveTransaction], balance: CurrencyBalance, fx_rate: float, terminal_date: datetime
) -> list[CashFlow]:
    flows = [
        (t.date, (-1 if t.type == "DEPOSIT" else 1) * t.amount_native * fx_rate)
        for t in transactions
        if t.currency == balance.currency
    ]
    market_value_chf = balance.market_value_native * fx_rate
    if market_value_chf > 0:
        flows.append((terminal_date, market_value_chf))
    return flows
