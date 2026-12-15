"""Live price/FX fetching via yfinance — an unofficial Yahoo Finance data
source, no API key needed.

Two risks worth knowing about:
- `Ticker.fast_info` key names have shifted across yfinance releases before
  and may again — if fetches start failing, check `Ticker(...).fast_info.keys()`
  against what's used here.
- `Ticker.history()` returns a timezone-aware pandas index, but NOT
  necessarily in UTC (it uses the exchange's local timezone) — comparisons
  below rely on Python correctly comparing aware datetimes across timezones,
  which works, but every `date` passed in here must be tz-aware (never
  naive) or the comparison raises.

`fetch_current_price`/`fetch_fx_rate_to_chf` are wrapped in an in-memory
TTL cache. This isn't about staleness tolerance so much as concurrency: a
portfolio rollup fans out one yfinance call per open ticker (plus one per
distinct currency) via a thread pool, and under CPU-limited hosting
(observed: Render's free tier) that fan-out doesn't achieve real
parallelism — total latency degrades toward the *sum* of each call's
latency rather than the max. The cache doesn't fix that underlying
concurrency ceiling, but it does mean repeated page loads/navigation
within the TTL window reuse already-fetched quotes instead of repeating
the full fan-out.

The TTL (180s) is deliberately aligned with the frontend's shortest
auto-refresh option (3 min) — short enough that an auto-refresh cycle
always lands on an expired entry and gets genuinely live data, long
enough that navigating between pages (which independently call
/portfolio-rollup and /passive-rollup) reuses one fetch instead of
repeating it per page. The frontend's explicit "Refresh" button passes
`force_refresh=True` to bypass the cache entirely — clicking refresh
must never silently return stale data.

`fetch_trailing_annual_dividend` reads past dividends (by ex-dividend date)
from the chart endpoint, since the quoteSummary dividend fields need a Yahoo
crumb, which Yahoo refuses to cloud hosts. Its cache is deliberately exempt
from force refresh: entries live 12 hours (failures 15 minutes) because a
payout changes only a few times a year. Yahoo labels these amounts with the
listing's currency, though some funds' distributions may really be in their
declaration currency (e.g. USD for an LSE-listed fund); that is not detected.
A one-off special dividend in the latest year is counted as if it recurred,
and one paid shortly before a regular dividend narrows the payer's shortest
gap, which can let an earlier payment back into the counted year.
"""

import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pandas as pd
import yfinance as yf

_CACHE_TTL_SECONDS = 180.0
_DIVIDEND_CACHE_TTL_SECONDS = 12 * 60 * 60.0
_FAILED_DIVIDEND_CACHE_TTL_SECONDS = 15 * 60.0
_cache_lock = threading.Lock()
_price_cache: dict[str, tuple[float, "PriceQuote"]] = {}
_fx_cache: dict[str, tuple[float, float]] = {}
_dividend_cache: dict[str, tuple[float, "TrailingDividend"]] = {}
_failed_dividend_cache: dict[str, tuple[float, str]] = {}

PENCE_CURRENCY = "GBp"
PENCE_PER_POUND = 100.0

DIVIDEND_HISTORY_PERIOD = "2y"
DAYS_PER_YEAR = 365
LAPSED_PAYER_AFTER_DAYS = 456
MISSED_PAYMENT_GAP_MULTIPLE = 1.5


def clear_quote_cache() -> None:
    """Test-only: the module-level cache otherwise persists across test
    cases within the same pytest process, which would leak a mocked quote
    or dividend from one test into another test reusing the same
    ticker/currency."""
    with _cache_lock:
        _price_cache.clear()
        _fx_cache.clear()
        _dividend_cache.clear()
        _failed_dividend_cache.clear()


@dataclass
class PriceQuote:
    price: float  # major units (e.g. GBP not GBX)
    currency: str  # normalized (GBp -> GBP)
    timestamp: datetime
    source: str  # "yahoo"
    daily_change_percent: float
    daily_change: float


@dataclass
class TrailingDividend:
    """Dividends per share of the latest year's payments, by ex-dividend
    date, in major units (GBp normalized to GBP)."""

    per_share: float
    currency: str


def fetch_current_price(yahoo_ticker: str, *, force_refresh: bool = False) -> PriceQuote:
    now = time.monotonic()
    if not force_refresh:
        with _cache_lock:
            cached = _price_cache.get(yahoo_ticker)
            if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
                return cached[1]

    quote = _fetch_current_price_uncached(yahoo_ticker)

    with _cache_lock:
        _price_cache[yahoo_ticker] = (now, quote)
    return quote


def _finite(value: float | None) -> bool:
    """True only for a real, usable number — None and NaN are both falsy
    in the "missing" sense we want, but NaN is truthy under a plain `if`
    check, so a bare `if value` guard silently lets it through. Confirmed
    live: fast_info occasionally hands back NaN (not None) for
    regularMarketPreviousClose/lastPrice, and a NaN daily_change/
    daily_change_percent computed from it survives all the way into a
    JSON payload sent to Gemini, which rejects the literal NaN token
    outright (standard JSON has no NaN) - a downstream 400, not a crash
    here. math.isfinite also rejects +/-inf for the same reason."""
    return value is not None and math.isfinite(value)


def _valid_price(value: float | None) -> bool:
    """A usable traded price: finite and positive."""
    return _finite(value) and value > 0


def _fetch_current_price_uncached(yahoo_ticker: str) -> PriceQuote:
    ticker = yf.Ticker(yahoo_ticker)
    fast = ticker.fast_info

    raw_price = fast.get("lastPrice")
    raw_currency = fast.get("currency")
    # fast_info["previousClose"] is unreliable — verified against .get_info()
    # (Yahoo's own regularMarketChangePercent) and historical closes across
    # several tickers, it's sometimes off by a small amount and was observed
    # wildly wrong for AMZN on a >15% single-day move (257.95 vs the real
    # 235.5 prior close, understating the day's gain by two-thirds).
    # regularMarketPreviousClose matched the true previous close every time
    # it was checked — prefer it, falling back to previousClose only if it's
    # ever missing (or NaN — see _finite).
    regular_previous_close = fast.get("regularMarketPreviousClose")
    previous_close = regular_previous_close if _finite(regular_previous_close) else fast.get("previousClose")

    if not _valid_price(raw_price):
        # Defensive fallback — fast_info has occasionally been missing a
        # field yfinance normally provides; try the last close from history
        # before giving up entirely.
        raw_price, previous_close = _last_two_closes(ticker, yahoo_ticker)

    daily_change = (raw_price - previous_close) if _valid_price(previous_close) else 0.0
    daily_change_percent = (daily_change / previous_close * 100) if _valid_price(previous_close) else 0.0
    price, currency = _to_major_units(raw_price, raw_currency)
    major_daily_change, _ = _to_major_units(daily_change, raw_currency)
    return PriceQuote(
        price=price,
        currency=currency,
        timestamp=datetime.now(timezone.utc),  # always "now" (fetch time), never from the Yahoo response
        source="yahoo",
        daily_change_percent=daily_change_percent,
        daily_change=major_daily_change,
    )


def _last_two_closes(ticker: yf.Ticker, yahoo_ticker: str) -> tuple[float, float]:
    hist = ticker.history(period="5d", interval="1d")
    if hist.empty:
        raise RuntimeError(f"No price history available from Yahoo Finance for {yahoo_ticker}")
    last_close = float(hist["Close"].iloc[-1])
    previous_close = float(hist["Close"].iloc[-2]) if len(hist) > 1 else last_close
    if not _valid_price(last_close):
        raise RuntimeError(f"No valid price from Yahoo Finance for {yahoo_ticker}")
    return last_close, previous_close


def _to_major_units(amount: float, currency: str | None) -> tuple[float, str | None]:
    # Yahoo's explicit signal for pence (lowercase p) — chosen over any
    # price-magnitude heuristic since a 45p stock would defeat a ">100" guess.
    if currency == PENCE_CURRENCY:
        return amount / PENCE_PER_POUND, "GBP"
    return amount, currency


def fetch_trailing_annual_dividend(yahoo_ticker: str) -> TrailingDividend:
    now = time.monotonic()
    with _cache_lock:
        _raise_if_failed_recently(yahoo_ticker, now)
        cached = _dividend_cache.get(yahoo_ticker)
        if cached is not None and now - cached[0] < _DIVIDEND_CACHE_TTL_SECONDS:
            return cached[1]

    dividend = _fetch_remembering_failure(yahoo_ticker, now)

    with _cache_lock:
        _dividend_cache[yahoo_ticker] = (now, dividend)
        _failed_dividend_cache.pop(yahoo_ticker, None)
    return dividend


def _raise_if_failed_recently(yahoo_ticker: str, now: float) -> None:
    failure = _failed_dividend_cache.get(yahoo_ticker)
    if failure is not None and now - failure[0] < _FAILED_DIVIDEND_CACHE_TTL_SECONDS:
        raise RuntimeError(failure[1])


def _fetch_remembering_failure(yahoo_ticker: str, now: float) -> TrailingDividend:
    try:
        return _fetch_trailing_annual_dividend_uncached(yahoo_ticker)
    except Exception as exc:
        with _cache_lock:
            _failed_dividend_cache[yahoo_ticker] = (now, str(exc))
        raise


def _fetch_trailing_annual_dividend_uncached(yahoo_ticker: str) -> TrailingDividend:
    ticker = yf.Ticker(yahoo_ticker)
    hist = ticker.history(period=DIVIDEND_HISTORY_PERIOD, interval="1d", actions=True)
    if hist.empty:
        raise RuntimeError(f"No dividend history available from Yahoo Finance for {yahoo_ticker}")
    # Costs a second chart request: yfinance fetches the exchange schedule before returning metadata.
    raw_currency = ticker.history_metadata.get("currency")
    if not raw_currency:
        raise RuntimeError(f"No dividend currency from Yahoo Finance for {yahoo_ticker}")
    raw_total = _latest_year_of_dividends(hist, yahoo_ticker)
    per_share, currency = _to_major_units(raw_total, raw_currency)
    return TrailingDividend(per_share=per_share, currency=currency)


def _latest_year_of_dividends(hist: pd.DataFrame, yahoo_ticker: str) -> float:
    if "Dividends" not in hist.columns:
        return 0.0
    dividends = hist["Dividends"]
    if not dividends.map(_finite).all():
        raise RuntimeError(f"No valid dividend total from Yahoo Finance for {yahoo_ticker}")
    payments = dividends[dividends > 0]
    if payments.empty:
        return 0.0
    gaps_days = _gaps_between_payments_days(payments)
    latest_year = _payments_of_the_latest_year(payments, gaps_days)
    if _has_lapsed(latest_year.index[-1], len(latest_year), gaps_days):
        return 0.0
    return float(latest_year.sum())


def _gaps_between_payments_days(payments: pd.Series) -> pd.Series:
    return payments.index.to_series().diff().dropna().dt.days


def _payments_of_the_latest_year(payments: pd.Series, gaps_days: pd.Series) -> pd.Series:
    # Anchored at the latest ex-date, and ending half the payer's shortest gap
    # short of a year: the previous year's matching payment stays out even if
    # the ex-date moved, while every regular payment of the year stays in.
    if gaps_days.empty:
        return payments
    year_days = DAYS_PER_YEAR - gaps_days.min() / 2
    cutoff = payments.index[-1] - pd.Timedelta(days=year_days)
    return payments[payments.index > cutoff]


def _has_lapsed(last_ex_date: pd.Timestamp, payments_per_year: int, gaps_days: pd.Series) -> bool:
    expected_gap_days = max([DAYS_PER_YEAR / payments_per_year, *gaps_days])
    lapse_after_days = min(LAPSED_PAYER_AFTER_DAYS, MISSED_PAYMENT_GAP_MULTIPLE * expected_gap_days)
    return _days_since(last_ex_date) > lapse_after_days


def _days_since(moment: pd.Timestamp) -> int:
    return (pd.Timestamp.now(tz="UTC") - moment).days


def fetch_fx_rate_to_chf(native_currency: str, *, force_refresh: bool = False) -> float:
    if native_currency == "CHF":
        return 1.0

    now = time.monotonic()
    if not force_refresh:
        with _cache_lock:
            cached = _fx_cache.get(native_currency)
            if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
                return cached[1]

    ticker = yf.Ticker(f"{native_currency}CHF=X")
    rate = ticker.fast_info.get("lastPrice")
    if not _valid_price(rate):
        raise RuntimeError(f"No valid FX rate from Yahoo Finance for {native_currency}CHF=X")

    with _cache_lock:
        _fx_cache[native_currency] = (now, rate)
    return rate


def fetch_historical_fx_rate(native_currency: str, date: datetime) -> float:
    """Used when entering a transaction dated in the past, so fx_rate_to_chf
    reflects the rate at that time rather than today's.
    """
    if native_currency == "CHF":
        return 1.0
    ticker = yf.Ticker(f"{native_currency}CHF=X")
    # FX doesn't trade every calendar day (weekends/holidays) — look back up
    # to 7 days for the closest prior trading day.
    period1 = date - timedelta(days=7)
    period2 = date + timedelta(days=1)
    hist = ticker.history(start=period1, end=period2, interval="1d")
    filtered = hist[hist.index <= date]
    if filtered.empty:
        raise RuntimeError(f"No historical FX rate found for {native_currency}CHF=X near {date.date().isoformat()}")
    rate = float(filtered["Close"].iloc[-1])
    if not _valid_price(rate):
        raise RuntimeError(f"No valid historical FX rate found for {native_currency}CHF=X near {date.date().isoformat()}")
    return rate
