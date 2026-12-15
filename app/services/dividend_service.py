"""Display-only forward dividend income per open holding, from the cached
fundamentals' dividend_rate. Never changes a stored financial amount.
"""

from sqlalchemy.orm import Session

from app.schemas.portfolio import OpenTickerRollup, PortfolioDividends, TickerDividend
from app.services.fundamentals.base import FundamentalsData
from app.services.fundamentals.cache import FundamentalsEntry, get_fundamentals
from app.services.fundamentals.service import has_usable_fundamentals, yahoo_symbols_for_open_tickers
from app.services.portfolio_rollup_service import compute_portfolio_rollup

PERCENT = 100.0


def compute_portfolio_dividends(db: Session, user_id: str, *, force_refresh: bool = False) -> PortfolioDividends:
    rollup = compute_portfolio_rollup(db, user_id, force_refresh=force_refresh)
    rate_by_covered_ticker = _dividend_rate_by_covered_ticker(db, user_id, rollup.open_tickers)
    tickers = [_ticker_dividend(row, rate_by_covered_ticker.get(row.ticker)) for row in rollup.open_tickers]
    total_annual_dividend_chf = sum(t.annual_dividend_chf for t in tickers if t.annual_dividend_chf is not None)
    covered_market_value_chf = sum(
        row.market_value_chf for row in rollup.open_tickers if row.ticker in rate_by_covered_ticker
    )
    return PortfolioDividends(
        tickers=tickers,
        total_annual_dividend_chf=total_annual_dividend_chf,
        portfolio_dividend_yield_pct=_percent_or_none(total_annual_dividend_chf, covered_market_value_chf),
        covered_percent=_percent_or_none(covered_market_value_chf, rollup.total_market_value_chf) or 0.0,
        uncovered_tickers=[row.ticker for row in rollup.open_tickers if row.ticker not in rate_by_covered_ticker],
        price_errors=rollup.price_errors,
    )


def _dividend_rate_by_covered_ticker(
    db: Session, user_id: str, open_tickers: list[OpenTickerRollup]
) -> dict[str, float]:
    """Forward annual dividend per share (0.0 for a confirmed non-payer) of
    every holding whose fundamentals can be trusted; the others are absent."""
    symbol_by_ticker = yahoo_symbols_for_open_tickers(db, user_id, open_tickers)
    entries = get_fundamentals(db, list(symbol_by_ticker.values()))
    rate_by_ticker: dict[str, float] = {}
    for row in open_tickers:
        rate = _trusted_dividend_rate(entries.get(symbol_by_ticker.get(row.ticker)), row.native_currency)
        if rate is not None:
            rate_by_ticker[row.ticker] = rate
    return rate_by_ticker


def _trusted_dividend_rate(entry: FundamentalsEntry | None, native_currency: str) -> float | None:
    if not has_usable_fundamentals(entry):
        return None
    data = entry.data
    if data.currency and data.currency != native_currency:
        return None
    if data.dividend_rate:
        return data.dividend_rate
    return 0.0 if _is_confirmed_non_payer(data) else None


def _is_confirmed_non_payer(data: FundamentalsData) -> bool:
    """Yahoo omits the rate for many funds (no sector) and for some payers
    it still reports a yield for, so a missing rate alone proves nothing."""
    reports_a_yield = bool(data.dividend_yield and data.dividend_yield > 0)
    return data.sector is not None and not reports_a_yield


def _ticker_dividend(row: OpenTickerRollup, dividend_rate: float | None) -> TickerDividend:
    if dividend_rate is None:
        return TickerDividend(ticker=row.ticker, native_currency=row.native_currency)
    annual_dividend_native = dividend_rate * row.current_shares
    return TickerDividend(
        ticker=row.ticker,
        native_currency=row.native_currency,
        annual_dividend_per_share_native=dividend_rate,
        annual_dividend_native=annual_dividend_native,
        annual_dividend_chf=annual_dividend_native * row.current_fx_rate_to_chf,
        dividend_yield_pct=_percent_or_none(dividend_rate, row.current_price_native),
    )


def _percent_or_none(part: float, whole: float) -> float | None:
    return part / whole * PERCENT if whole else None
