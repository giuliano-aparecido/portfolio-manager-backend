import math
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pandas as pd
import pytest

from app.services import price_service


def fake_ticker(
    fast_info: dict | None = None, history_df: pd.DataFrame | None = None, history_metadata: dict | None = None
) -> MagicMock:
    ticker = MagicMock()
    ticker.fast_info = fast_info or {}
    ticker.history.return_value = history_df if history_df is not None else pd.DataFrame()
    ticker.history_metadata = history_metadata or {}
    return ticker


class TestFetchCurrentPrice:
    def test_normal_quote_passes_through(self, monkeypatch) -> None:
        ticker = fake_ticker({"lastPrice": 150.0, "currency": "USD", "previousClose": 145.0})
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        quote = price_service.fetch_current_price("AAPL")

        assert quote.price == 150.0
        assert quote.currency == "USD"
        assert quote.daily_change == 5.0
        assert quote.daily_change_percent == pytest.approx(5.0 / 145.0 * 100)
        assert quote.source == "yahoo"

    def test_prefers_regular_market_previous_close_over_previous_close(self, monkeypatch) -> None:
        # Regression test: fast_info["previousClose"] has been observed
        # wrong (verified against yfinance's own get_info() and historical
        # closes) while regularMarketPreviousClose matched the true prior
        # close every time it was checked - e.g. AMZN showing a 5% gain
        # instead of the real >15% because previousClose was stale/wrong.
        ticker = fake_ticker({
            "lastPrice": 271.33, "currency": "USD",
            "previousClose": 257.95,  # wrong, per the observed real-world bug
            "regularMarketPreviousClose": 235.50,  # correct
        })
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        quote = price_service.fetch_current_price("AMZN")

        assert quote.daily_change_percent == pytest.approx((271.33 - 235.50) / 235.50 * 100)
        assert quote.daily_change_percent > 15

    def test_falls_back_to_previous_close_when_regular_market_previous_close_missing(self, monkeypatch) -> None:
        ticker = fake_ticker({"lastPrice": 150.0, "currency": "USD", "previousClose": 145.0})
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        quote = price_service.fetch_current_price("AAPL")

        assert quote.daily_change_percent == pytest.approx(5.0 / 145.0 * 100)

    def test_gbp_pence_marker_divides_price_and_change_by_100(self, monkeypatch) -> None:
        ticker = fake_ticker({"lastPrice": 11440.0, "currency": "GBp", "previousClose": 11400.0})
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        quote = price_service.fetch_current_price("THRL.L")

        assert quote.price == 114.4
        assert quote.currency == "GBP"
        assert quote.daily_change == pytest.approx(0.4)

    def test_raises_when_no_valid_price_and_history_empty(self, monkeypatch) -> None:
        ticker = fake_ticker({"lastPrice": None, "currency": "USD"}, history_df=pd.DataFrame())
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        with pytest.raises(RuntimeError, match="No price history available from Yahoo Finance for BADTICKER"):
            price_service.fetch_current_price("BADTICKER")

    def test_falls_back_to_history_when_fast_info_price_missing(self, monkeypatch) -> None:
        hist = pd.DataFrame({"Close": [95.0, 100.0]}, index=pd.to_datetime(["2024-01-01", "2024-01-02"], utc=True))
        ticker = fake_ticker({"lastPrice": None, "currency": "USD"}, history_df=hist)
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        quote = price_service.fetch_current_price("AAPL")
        assert quote.price == 100.0

    def test_zero_previous_close_reports_zero_change_instead_of_crashing(self, monkeypatch) -> None:
        # Regression: a previous_close of exactly 0.0 is bad data (no real
        # stock has a $0.00 prior close), same family as the NaN case, but
        # `_finite(0.0)` is True - using it (instead of `_valid_price`, which
        # also requires >0) for the daily_change_percent division would
        # divide by zero and crash get_holdings with an unhandled
        # ZeroDivisionError, worse than the original NaN-in-JSON bug.
        ticker = fake_ticker({
            "lastPrice": 150.0, "currency": "USD",
            "regularMarketPreviousClose": 0.0,
            "previousClose": 0.0,
        })
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        quote = price_service.fetch_current_price("AAPL")

        assert quote.daily_change == 0.0
        assert quote.daily_change_percent == 0.0

    def test_nan_previous_close_reports_zero_change_instead_of_nan(self, monkeypatch) -> None:
        # Regression test for the get_holdings NaN bug - see _finite()'s
        # docstring for the full story.
        ticker = fake_ticker({
            "lastPrice": 150.0, "currency": "USD",
            "regularMarketPreviousClose": float("nan"),
            "previousClose": float("nan"),
        })
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        quote = price_service.fetch_current_price("AAPL")

        assert quote.price == 150.0
        assert quote.daily_change == 0.0
        assert quote.daily_change_percent == 0.0
        assert math.isfinite(quote.daily_change)
        assert math.isfinite(quote.daily_change_percent)

    def test_nan_previous_close_falls_back_to_the_other_field(self, monkeypatch) -> None:
        # regularMarketPreviousClose NaN, but the (normally-distrusted)
        # previousClose field is a real number - still better than
        # reporting zero change when a genuine value is available.
        ticker = fake_ticker({
            "lastPrice": 150.0, "currency": "USD",
            "regularMarketPreviousClose": float("nan"),
            "previousClose": 145.0,
        })
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        quote = price_service.fetch_current_price("AAPL")

        assert quote.daily_change == 5.0
        assert quote.daily_change_percent == pytest.approx(5.0 / 145.0 * 100)

    def test_nan_last_price_falls_back_to_history(self, monkeypatch) -> None:
        # fast_info["lastPrice"] can also come back NaN rather than None -
        # the "missing price" guard must catch that too, not just falsy/None.
        hist = pd.DataFrame({"Close": [95.0, 100.0]}, index=pd.to_datetime(["2024-01-01", "2024-01-02"], utc=True))
        ticker = fake_ticker({"lastPrice": float("nan"), "currency": "USD"}, history_df=hist)
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        quote = price_service.fetch_current_price("AAPL")

        assert quote.price == 100.0
        assert math.isfinite(quote.daily_change)
        assert math.isfinite(quote.daily_change_percent)

    def test_raises_when_history_fallback_is_also_nan(self, monkeypatch) -> None:
        # A NaN closing price in the history fallback itself must not
        # silently propagate either - fail loudly like any other unusable
        # price, rather than handing back a NaN-derived quote.
        hist = pd.DataFrame({"Close": [95.0, float("nan")]}, index=pd.to_datetime(["2024-01-01", "2024-01-02"], utc=True))
        ticker = fake_ticker({"lastPrice": None, "currency": "USD"}, history_df=hist)
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        with pytest.raises(RuntimeError, match="No valid price from Yahoo Finance for AAPL"):
            price_service.fetch_current_price("AAPL")


class TestQuoteCache:
    def test_repeated_price_fetch_within_ttl_reuses_cached_quote(self, monkeypatch) -> None:
        ticker_ctor = MagicMock(return_value=fake_ticker({"lastPrice": 150.0, "currency": "USD", "previousClose": 145.0}))
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)

        first = price_service.fetch_current_price("AAPL")
        second = price_service.fetch_current_price("AAPL")

        assert first.price == second.price == 150.0
        ticker_ctor.assert_called_once()

    def test_repeated_fx_fetch_within_ttl_reuses_cached_rate(self, monkeypatch) -> None:
        ticker_ctor = MagicMock(return_value=fake_ticker({"lastPrice": 0.91}))
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)

        assert price_service.fetch_fx_rate_to_chf("USD") == 0.91
        assert price_service.fetch_fx_rate_to_chf("USD") == 0.91
        ticker_ctor.assert_called_once()

    def test_expired_cache_entry_triggers_a_fresh_fetch(self, monkeypatch) -> None:
        ticker_ctor = MagicMock(return_value=fake_ticker({"lastPrice": 150.0, "currency": "USD", "previousClose": 145.0}))
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)
        monkeypatch.setattr(price_service, "_CACHE_TTL_SECONDS", 0.0)

        price_service.fetch_current_price("AAPL")
        price_service.fetch_current_price("AAPL")

        assert ticker_ctor.call_count == 2

    def test_different_tickers_are_cached_independently(self, monkeypatch) -> None:
        tickers = {
            "AAPL": fake_ticker({"lastPrice": 150.0, "currency": "USD", "previousClose": 145.0}),
            "MSFT": fake_ticker({"lastPrice": 300.0, "currency": "USD", "previousClose": 295.0}),
        }
        monkeypatch.setattr(price_service.yf, "Ticker", lambda t: tickers[t])

        assert price_service.fetch_current_price("AAPL").price == 150.0
        assert price_service.fetch_current_price("MSFT").price == 300.0

    def test_force_refresh_bypasses_a_warm_price_cache(self, monkeypatch) -> None:
        ticker_ctor = MagicMock(return_value=fake_ticker({"lastPrice": 150.0, "currency": "USD", "previousClose": 145.0}))
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)

        price_service.fetch_current_price("AAPL")
        price_service.fetch_current_price("AAPL", force_refresh=True)

        assert ticker_ctor.call_count == 2

    def test_force_refresh_bypasses_a_warm_fx_cache(self, monkeypatch) -> None:
        ticker_ctor = MagicMock(return_value=fake_ticker({"lastPrice": 0.91}))
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)

        price_service.fetch_fx_rate_to_chf("USD")
        price_service.fetch_fx_rate_to_chf("USD", force_refresh=True)

        assert ticker_ctor.call_count == 2

    def test_force_refresh_still_repopulates_the_cache(self, monkeypatch) -> None:
        # A force-refreshed value should still be cached afterward, so a
        # subsequent normal (non-forced) call within the TTL reuses it
        # rather than always re-fetching.
        ticker_ctor = MagicMock(return_value=fake_ticker({"lastPrice": 150.0, "currency": "USD", "previousClose": 145.0}))
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)

        price_service.fetch_current_price("AAPL", force_refresh=True)
        price_service.fetch_current_price("AAPL")

        assert ticker_ctor.call_count == 1


class TestFetchFxRateToChf:
    def test_chf_shortcut_makes_no_network_call(self, monkeypatch) -> None:
        ticker_ctor = MagicMock()
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)

        rate = price_service.fetch_fx_rate_to_chf("CHF")

        assert rate == 1.0
        ticker_ctor.assert_not_called()

    def test_normal_rate(self, monkeypatch) -> None:
        ticker = fake_ticker({"lastPrice": 0.91})
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        assert price_service.fetch_fx_rate_to_chf("USD") == 0.91

    def test_raises_on_invalid_rate(self, monkeypatch) -> None:
        ticker = fake_ticker({"lastPrice": 0})
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        with pytest.raises(RuntimeError, match="No valid FX rate from Yahoo Finance for USDCHF=X"):
            price_service.fetch_fx_rate_to_chf("USD")

    def test_raises_on_nan_rate(self, monkeypatch) -> None:
        # Same get_holdings NaN-into-JSON bug, via the FX path instead of
        # the price path - a NaN fast_info["lastPrice"] here would
        # otherwise flow into market_value_chf/current_fx_rate_to_chf.
        ticker = fake_ticker({"lastPrice": float("nan")})
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        with pytest.raises(RuntimeError, match="No valid FX rate from Yahoo Finance for USDCHF=X"):
            price_service.fetch_fx_rate_to_chf("USD")


class TestFetchHistoricalFxRate:
    def test_chf_shortcut_makes_no_network_call(self, monkeypatch) -> None:
        ticker_ctor = MagicMock()
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)

        rate = price_service.fetch_historical_fx_rate("CHF", datetime(2024, 1, 1, tzinfo=timezone.utc))

        assert rate == 1.0
        ticker_ctor.assert_not_called()

    def test_takes_closest_prior_trading_day_across_a_weekend(self, monkeypatch) -> None:
        # Target is a Sunday; only Fri/Sat/Sun rows exist in the fake
        # history, and the weekend rows shouldn't exist in real data, but
        # this proves the "<=" filter + "last row" logic picks the closest
        # trading day at or before the target, not just the literal last row.
        hist = pd.DataFrame(
            {"Close": [0.85, 0.86, 0.90]},
            index=pd.to_datetime(["2023-12-22", "2023-12-27", "2024-01-05"], utc=True),
        )
        ticker = fake_ticker(history_df=hist)
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        rate = price_service.fetch_historical_fx_rate("USD", datetime(2023, 12, 29, tzinfo=timezone.utc))

        assert rate == 0.86  # Dec 27 is the closest date <= Dec 29; Jan 5 excluded (after target)

    def test_raises_on_nan_historical_rate(self, monkeypatch) -> None:
        # Same get_holdings NaN-into-JSON bug, via a stored fx_rate_to_chf
        # (portfolio_rollup_service sums this into dividends_chf).
        hist = pd.DataFrame({"Close": [float("nan")]}, index=pd.to_datetime(["2023-12-27"], utc=True))
        ticker = fake_ticker(history_df=hist)
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        with pytest.raises(RuntimeError, match="No valid historical FX rate found for USDCHF=X"):
            price_service.fetch_historical_fx_rate("USD", datetime(2023, 12, 29, tzinfo=timezone.utc))

    def test_raises_when_no_quotes_at_or_before_target(self, monkeypatch) -> None:
        hist = pd.DataFrame({"Close": [0.90]}, index=pd.to_datetime(["2024-01-05"], utc=True))
        ticker = fake_ticker(history_df=hist)
        monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)

        with pytest.raises(RuntimeError, match="No historical FX rate found for USDCHF=X near 2023-12-29"):
            price_service.fetch_historical_fx_rate("USD", datetime(2023, 12, 29, tzinfo=timezone.utc))


def dividend_history(amount_by_days_ago: dict[int, float]) -> pd.DataFrame:
    """Daily history with today's row plus one row per payment, oldest first."""
    days_ago = sorted({0, *amount_by_days_ago}, reverse=True)
    today = pd.Timestamp.now(tz="UTC").normalize()
    return pd.DataFrame(
        {"Close": [100.0] * len(days_ago), "Dividends": [amount_by_days_ago.get(d, 0.0) for d in days_ago]},
        index=[today - pd.Timedelta(days=d) for d in days_ago],
    )


def install_dividend_history(monkeypatch, history: pd.DataFrame, currency: str | None = "USD") -> MagicMock:
    ticker = fake_ticker(history_df=history, history_metadata={"currency": currency} if currency else {})
    monkeypatch.setattr(price_service.yf, "Ticker", lambda _: ticker)
    return ticker


def latest_year_of_dividends(monkeypatch, payments: dict[int, float]) -> float:
    install_dividend_history(monkeypatch, dividend_history(payments))
    return price_service.fetch_trailing_annual_dividend("ANY").per_share


class TestTrailingAnnualDividendCycle:
    def test_quarterly_payer_sums_its_last_four_payments_from_two_years_of_history(self, monkeypatch) -> None:
        payments = {700: 0.24, 610: 0.24, 520: 0.24, 430: 0.25, 340: 0.25, 250: 0.25, 160: 0.26, 70: 0.27}
        ticker = install_dividend_history(monkeypatch, dividend_history(payments))

        dividend = price_service.fetch_trailing_annual_dividend("AAPL")

        assert dividend.per_share == pytest.approx(0.25 + 0.25 + 0.26 + 0.27)
        assert dividend.currency == "USD"
        ticker.history.assert_called_once_with(period="2y", interval="1d", actions=True)

    def test_quarterly_payer_with_a_drifted_ninth_ex_date_sums_its_last_four(self, monkeypatch) -> None:
        payments = {725: 0.2, 640: 0.2, 550: 0.2, 460: 0.2, 370: 0.2, 280: 0.3, 190: 0.3, 100: 0.3, 10: 0.3}

        assert latest_year_of_dividends(monkeypatch, payments) == pytest.approx(1.2)

    def test_quarterly_payer_with_only_seven_ex_dates_in_two_years_sums_its_last_four(self, monkeypatch) -> None:
        payments = {635: 0.3, 545: 0.6, 455: 0.3, 365: 0.3, 270: 0.3, 180: 0.6, 90: 0.4}

        assert latest_year_of_dividends(monkeypatch, payments) == pytest.approx(0.3 + 0.3 + 0.6 + 0.4)

    def test_annual_payer_whose_ex_date_moved_weeks_earlier_counts_only_its_latest_payment(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {366: 3.00, 20: 3.10}) == pytest.approx(3.10)

    def test_quarterly_payer_whose_latest_ex_date_came_weeks_early_sums_exactly_four(self, monkeypatch) -> None:
        payments = {700: 0.2, 610: 0.2, 520: 0.2, 430: 0.2, 340: 0.3, 250: 0.3, 160: 0.3, 90: 0.3}

        assert latest_year_of_dividends(monkeypatch, payments) == pytest.approx(1.2)

    def test_annual_payer_with_an_early_ex_date_counts_only_its_latest_payment(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {364: 3.00, 4: 3.10}) == pytest.approx(3.10)

    def test_annual_payer_with_three_ex_dates_in_two_years_counts_only_its_latest_payment(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {727: 3.00, 365: 3.00, 4: 3.10}) == pytest.approx(3.10)

    def test_annual_payer_with_a_yearly_extra_payment_sums_the_regular_and_the_extra(self, monkeypatch) -> None:
        payments = {700: 3.0, 600: 0.5, 335: 3.1, 240: 0.6}

        assert latest_year_of_dividends(monkeypatch, payments) == pytest.approx(3.1 + 0.6)

    def test_interim_and_final_payer_with_uneven_gaps_sums_its_last_two(self, monkeypatch) -> None:
        payments = {605: 20.0, 485: 10.0, 240: 21.0, 120: 11.0}

        assert latest_year_of_dividends(monkeypatch, payments) == pytest.approx(21.0 + 11.0)

    def test_semi_annual_payer_sums_its_last_two_payments(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {545: 1.0, 365: 1.1, 183: 1.2, 2: 1.3}) == pytest.approx(2.5)

    def test_monthly_payer_sums_its_last_twelve_payments(self, monkeypatch) -> None:
        payments = {5 + 30 * month: 0.10 if month < 12 else 0.05 for month in range(24)}

        assert latest_year_of_dividends(monkeypatch, payments) == pytest.approx(1.20)

    def test_monthly_payer_with_one_late_ex_date_sums_its_last_twelve_payments(self, monkeypatch) -> None:
        payments = {5 + 30 * month: 0.10 if month < 12 else 0.05 for month in range(24) if month != 3}
        payments[85] = 0.10

        assert latest_year_of_dividends(monkeypatch, payments) == pytest.approx(1.20)

    def test_young_listing_sums_the_payments_of_its_latest_year(self, monkeypatch) -> None:
        payments = {390: 0.1, 300: 0.1, 210: 0.2, 120: 0.2, 30: 0.2}

        assert latest_year_of_dividends(monkeypatch, payments) == pytest.approx(0.7)

    def test_pence_dividends_are_converted_to_pounds(self, monkeypatch) -> None:
        payments = {720: 60.0, 540: 60.0, 360: 60.96, 180: 60.96}
        install_dividend_history(monkeypatch, dividend_history(payments), currency="GBp")

        dividend = price_service.fetch_trailing_annual_dividend("BATS.L")

        assert dividend.per_share == pytest.approx(1.2192)
        assert dividend.currency == "GBP"


class TestTrailingAnnualDividendNonPayers:
    def test_annual_payer_whose_latest_ex_date_is_just_over_a_year_old_still_counts(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {370: 3.10}) == pytest.approx(3.10)

    def test_payer_whose_last_ex_date_is_over_fifteen_months_old_is_a_non_payer(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {700: 0.50, 520: 0.50}) == 0.0

    def test_quarterly_payer_that_stopped_three_payments_ago_is_a_non_payer(self, monkeypatch) -> None:
        payments = {660: 0.2, 570: 0.2, 480: 0.2, 390: 0.2, 300: 0.2}

        assert latest_year_of_dividends(monkeypatch, payments) == 0.0

    def test_quarterly_payer_that_switched_to_annual_is_not_a_non_payer(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {690: 0.25, 600: 0.25, 300: 1.0}) == pytest.approx(0.25 + 1.0)

    def test_annual_payer_last_paid_on_the_lapse_cutoff_still_counts(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {456: 3.10}) == pytest.approx(3.10)

    def test_annual_payer_last_paid_a_day_past_the_lapse_cutoff_is_a_non_payer(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {457: 3.10}) == 0.0

    def test_history_without_any_dividend_is_a_non_payer(self, monkeypatch) -> None:
        assert latest_year_of_dividends(monkeypatch, {}) == 0.0

    def test_history_without_a_dividends_column_is_a_non_payer(self, monkeypatch) -> None:
        install_dividend_history(monkeypatch, dividend_history({}).drop(columns="Dividends"))

        assert price_service.fetch_trailing_annual_dividend("AMZN").per_share == 0.0


class TestTrailingAnnualDividendFailures:
    def test_raises_when_history_is_empty(self, monkeypatch) -> None:
        install_dividend_history(monkeypatch, pd.DataFrame())

        with pytest.raises(RuntimeError, match="No dividend history available from Yahoo Finance for BADTICKER"):
            price_service.fetch_trailing_annual_dividend("BADTICKER")

    def test_raises_when_the_currency_is_missing(self, monkeypatch) -> None:
        install_dividend_history(monkeypatch, dividend_history({70: 0.26}), currency=None)

        with pytest.raises(RuntimeError, match="No dividend currency from Yahoo Finance for AAPL"):
            price_service.fetch_trailing_annual_dividend("AAPL")

    def test_raises_when_a_dividend_is_nan(self, monkeypatch) -> None:
        install_dividend_history(monkeypatch, dividend_history({160: float("nan"), 70: 0.27}))

        with pytest.raises(RuntimeError, match="No valid dividend total from Yahoo Finance for AAPL"):
            price_service.fetch_trailing_annual_dividend("AAPL")

    def test_raises_when_a_dividend_is_infinite(self, monkeypatch) -> None:
        install_dividend_history(monkeypatch, dividend_history({70: float("inf")}))

        with pytest.raises(RuntimeError, match="No valid dividend total from Yahoo Finance for AAPL"):
            price_service.fetch_trailing_annual_dividend("AAPL")


class TestTrailingAnnualDividendCache:
    def test_repeated_fetch_within_ttl_reuses_the_cached_dividend(self, monkeypatch) -> None:
        ticker_ctor = MagicMock(return_value=fake_ticker(history_df=dividend_history({70: 0.27}), history_metadata={"currency": "USD"}))
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)

        price_service.fetch_trailing_annual_dividend("AAPL")
        price_service.fetch_trailing_annual_dividend("AAPL")

        ticker_ctor.assert_called_once()

    def test_recent_failure_is_raised_again_without_refetching(self, monkeypatch) -> None:
        ticker_ctor = MagicMock(return_value=fake_ticker(history_df=pd.DataFrame()))
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)

        for _ in range(2):
            with pytest.raises(RuntimeError, match="No dividend history available from Yahoo Finance for GONE"):
                price_service.fetch_trailing_annual_dividend("GONE")

        ticker_ctor.assert_called_once()

    def test_successful_fetch_clears_a_stored_failure(self, monkeypatch) -> None:
        monkeypatch.setattr(price_service, "_FAILED_DIVIDEND_CACHE_TTL_SECONDS", 0.0)
        install_dividend_history(monkeypatch, pd.DataFrame())
        with pytest.raises(RuntimeError):
            price_service.fetch_trailing_annual_dividend("FLAKY")
        install_dividend_history(monkeypatch, dividend_history({70: 0.27}))
        price_service.fetch_trailing_annual_dividend("FLAKY")
        monkeypatch.setattr(price_service, "_FAILED_DIVIDEND_CACHE_TTL_SECONDS", 15 * 60.0)

        assert price_service.fetch_trailing_annual_dividend("FLAKY").per_share == pytest.approx(0.27)

    def test_failure_older_than_its_ttl_is_refetched(self, monkeypatch) -> None:
        ticker_ctor = MagicMock(return_value=fake_ticker(history_df=pd.DataFrame()))
        monkeypatch.setattr(price_service.yf, "Ticker", ticker_ctor)
        monkeypatch.setattr(price_service, "_FAILED_DIVIDEND_CACHE_TTL_SECONDS", 0.0)

        for _ in range(2):
            with pytest.raises(RuntimeError):
                price_service.fetch_trailing_annual_dividend("GONE")

        assert ticker_ctor.call_count == 2
