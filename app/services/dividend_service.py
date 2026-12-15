"""Display-only dividend income per open holding: the latest year of
dividends per share (by ex-dividend date), read from Yahoo's price history.
Never changes a stored financial amount.
"""

import logging
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.orm import Session

from app.schemas.portfolio import OpenTickerRollup, PortfolioDividends, TickerDividend
from app.services.concurrency import MAX_FETCH_WORKERS
from app.services.fundamentals.service import yahoo_symbols_for_open_tickers
from app.services.portfolio_rollup_service import compute_portfolio_rollup
from app.services.price_service import TrailingDividend, fetch_trailing_annual_dividend

logger = logging.getLogger(__name__)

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
    """Latest-year dividend per share (0.0 for a non-payer) of every holding
    whose dividend history was fetched and is listed in the holding's
    currency; the others are absent."""
    symbol_by_ticker = yahoo_symbols_for_open_tickers(db, user_id, open_tickers)
    fetchable_rows = [row for row in open_tickers if row.ticker in symbol_by_ticker]
    if not fetchable_rows:
        return {}

    def fetch_rate(row: OpenTickerRollup) -> float | None:
        return _rate_in_holding_currency(symbol_by_ticker[row.ticker], row.native_currency)

    with ThreadPoolExecutor(max_workers=min(len(fetchable_rows), MAX_FETCH_WORKERS)) as pool:
        rates = list(pool.map(fetch_rate, fetchable_rows))
    return {row.ticker: rate for row, rate in zip(fetchable_rows, rates) if rate is not None}


def _rate_in_holding_currency(yahoo_symbol: str, native_currency: str) -> float | None:
    dividend = _fetch_dividend_or_none(yahoo_symbol)
    if dividend is None or dividend.currency != native_currency:
        return None
    return dividend.per_share


def _fetch_dividend_or_none(yahoo_symbol: str) -> TrailingDividend | None:
    try:
        return fetch_trailing_annual_dividend(yahoo_symbol)
    # A failed fetch leaves the holding uncovered rather than failing the page.
    except Exception:  # noqa: BLE001
        logger.warning("trailing dividend fetch failed for %s", yahoo_symbol, exc_info=True)
        return None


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
