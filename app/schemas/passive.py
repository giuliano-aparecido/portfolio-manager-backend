from datetime import datetime

from app.schemas.common import CamelModel

# --- PassiveInvestment ---------------------------------------------------


class PassiveInvestmentCreateRequest(CamelModel):
    name: str | None = None
    type: str | None = None
    currency: str | None = None
    notes: str | None = None


class CurrencyGainLossInput(CamelModel):
    currency: str | None = None
    # None or "" clears the stored percentage for this currency.
    gain_loss_pct: float | str | None = None


class PassiveInvestmentUpdateRequest(CamelModel):
    name: str | None = None
    type: str | None = None
    currency: str | None = None
    notes: str | None = None
    # None leaves every stored percentage untouched; currencies not listed
    # are left untouched too.
    gain_loss_by_currency: list[CurrencyGainLossInput] | None = None


class CurrencyGainLossOut(CamelModel):
    currency: str
    gain_loss_pct: float | None
    gain_loss_updated_at: datetime | None


class PassiveInvestmentOut(CamelModel):
    id: int
    name: str
    type: str
    currency: str
    notes: str | None
    gain_loss_by_currency: list[CurrencyGainLossOut]
    created_at: datetime
    updated_at: datetime


# --- PassiveTransaction ---------------------------------------------------


class PassiveTransactionCreateRequest(CamelModel):
    type: str | None = None
    date: str | None = None
    currency: str | None = None
    amount_native: float | None = None
    notes: str | None = None


class PassiveTransactionUpdateRequest(CamelModel):
    type: str | None = None
    date: str | None = None
    currency: str | None = None
    amount_native: float | None = None
    notes: str | None = None


class PassiveTransactionOut(CamelModel):
    id: int
    passive_investment_id: int
    type: str
    date: datetime
    currency: str
    amount_native: float
    notes: str | None
    created_at: datetime


# --- PassiveRecurringDeposit ------------------------------------------------


class RecurringDepositCreateRequest(CamelModel):
    currency: str | None = None
    amount_native: float | None = None
    frequency: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    notes: str | None = None


class RecurringDepositUpdateRequest(CamelModel):
    currency: str | None = None
    amount_native: float | None = None
    frequency: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    notes: str | None = None


class RecurringDepositOut(CamelModel):
    id: int
    passive_investment_id: int
    currency: str
    amount_native: float
    start_date: datetime
    frequency: str
    end_date: datetime | None
    notes: str | None


# --- Detail / rollup -----------------------------------------------------


class PassiveTransactionRow(CamelModel):
    id: int
    date: datetime
    type: str
    currency: str
    amount_native: float
    notes: str | None


class PassiveRecurringDepositInfo(CamelModel):
    id: int
    currency: str
    amount_native: float
    start_date: datetime
    frequency: str
    end_date: datetime | None
    notes: str | None


class PassiveCurrencyBalance(CamelModel):
    """One currency of a passive investment. The CHF fields are None when
    that currency's FX rate could not be fetched (see fx_error).
    """

    currency: str
    cost_basis_native: float
    market_value_native: float
    unrealized_gain_native: float
    gain_loss_pct: float | None
    gain_loss_updated_at: datetime | None
    fx_rate_to_chf: float | None = None
    cost_basis_chf: float | None = None
    market_value_chf: float | None = None
    unrealized_gain_chf: float | None = None
    fx_error: str | None = None


class PassiveInvestmentDetail(CamelModel):
    id: int
    name: str
    type: str
    currency: str
    # Totals over the balances whose FX rate was available, converted at
    # the current rate.
    cost_basis_chf: float
    market_value_chf: float
    unrealized_gain_chf: float
    balances: list[PassiveCurrencyBalance]
    notes: str | None
    transactions: list[PassiveTransactionRow]
    recurring_deposit: PassiveRecurringDepositInfo | None


class PassiveInvestmentRollupRow(CamelModel):
    id: int
    name: str
    type: str
    currency: str
    currencies: list[str]
    cost_basis_chf: float
    market_value_chf: float
    unrealized_gain_chf: float
    notes: str | None


class PassiveFxError(CamelModel):
    currency: str
    error: str
    # Names of the investments excluded from the rollup because of this
    # currency's FX failure — without this, a dropped investment is
    # invisible: the currency-level error gives no way to tell which rows
    # (if any) are missing from the totals below.
    affected_investments: list[str]


class PassiveRollup(CamelModel):
    rows: list[PassiveInvestmentRollupRow]
    fx_errors: list[PassiveFxError]
    total_cost_basis_chf: float
    total_market_value_chf: float
    total_unrealized_gain_chf: float
