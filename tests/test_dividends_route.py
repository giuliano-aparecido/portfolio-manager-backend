"""GET /portfolio-dividends: the latest year of dividends (by ex-date) and
yield per open holding, against seeded Postgres data with mocked live
prices/FX and a mocked dividend-history fetch.
"""

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.dependencies.auth import get_authenticated_user_id
from app.exceptions import UnauthorizedError
from app.main import app
from app.models import PortfolioTransaction, TickerMetadata, User
from app.services.price_service import PriceQuote, TrailingDividend

PRICE_BY_SYMBOL = {"PAY": 100.0, "NOPAY": 50.0, "ETF.SW": 80.0, "UKCO.L": 25.0}
FX_TO_CHF_BY_CURRENCY = {"USD": 0.9, "CHF": 1.0, "GBP": 1.1}
SHARES = 10.0


DIVIDENDS_PER_MINUTE = 20


def _quote(symbol: str, force_refresh: bool = False) -> PriceQuote:
    return PriceQuote(
        price=PRICE_BY_SYMBOL[symbol], currency="X", timestamp=datetime.now(timezone.utc), source="yahoo",
        daily_change_percent=0.0, daily_change=0.0,
    )


@pytest.fixture
def install_dividends(monkeypatch):
    monkeypatch.setattr("app.services.portfolio_rollup_service.fetch_current_price", _quote)
    monkeypatch.setattr(
        "app.services.portfolio_rollup_service.fetch_fx_rate_to_chf",
        lambda currency, force_refresh=False: FX_TO_CHF_BY_CURRENCY[currency],
    )

    def install(dividend_by_symbol: dict[str, TrailingDividend]) -> None:
        def fetch(symbol: str) -> TrailingDividend:
            if symbol not in dividend_by_symbol:
                raise RuntimeError(f"No price history available from Yahoo Finance for {symbol}")
            return dividend_by_symbol[symbol]

        monkeypatch.setattr("app.services.dividend_service.fetch_trailing_annual_dividend", fetch)

    return install


@pytest.fixture
def unauthenticated_client(client: TestClient):
    def _raise_unauthorized():
        raise UnauthorizedError()

    app.dependency_overrides[get_authenticated_user_id] = _raise_unauthorized
    try:
        yield client
    finally:
        app.dependency_overrides.pop(get_authenticated_user_id, None)


def _hold(db: Session, user: User, ticker: str, market: str, currency: str) -> None:
    db.add(TickerMetadata(user_id=user.id, ticker=ticker, market=market, category="Stock", native_currency=currency))
    db.add(
        PortfolioTransaction(
            user_id=user.id, ticker=ticker, date=datetime(2024, 1, 1, tzinfo=timezone.utc), type="BUY",
            native_currency=currency, quantity=SHARES, price_per_share=10.0, fx_rate_to_chf=1.0,
        )
    )
    db.flush()


def _row(body: dict, ticker: str) -> dict:
    return next(row for row in body["tickers"] if row["ticker"] == ticker)


def test_usd_payer_dividend_is_converted_to_chf_and_yield_is_rate_over_price(
    authed_client: TestClient, db_session: Session, test_user: User, install_dividends
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    install_dividends({"PAY": TrailingDividend(per_share=2.0, currency="USD")})

    row = _row(authed_client.get("/portfolio-dividends").json(), "PAY")

    assert row["nativeCurrency"] == "USD"
    assert row["annualDividendPerShareNative"] == pytest.approx(2.0)
    assert row["annualDividendNative"] == pytest.approx(20.0)
    assert row["annualDividendCHF"] == pytest.approx(18.0)
    assert row["dividendYieldPct"] == pytest.approx(2.0)


def test_holding_that_paid_nothing_is_a_non_payer_that_dilutes_portfolio_yield(
    authed_client: TestClient, db_session: Session, test_user: User, install_dividends
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    _hold(db_session, test_user, "NOPAY", "NASDAQ", "USD")
    install_dividends({
        "PAY": TrailingDividend(per_share=2.0, currency="USD"),
        "NOPAY": TrailingDividend(per_share=0.0, currency="USD"),
    })

    body = authed_client.get("/portfolio-dividends").json()

    nopay = _row(body, "NOPAY")
    assert nopay["annualDividendPerShareNative"] == 0.0
    assert nopay["annualDividendNative"] == 0.0
    assert nopay["annualDividendCHF"] == 0.0
    assert nopay["dividendYieldPct"] == 0.0
    assert body["uncoveredTickers"] == []
    assert body["portfolioDividendYieldPct"] == pytest.approx(18.0 / (900.0 + 450.0) * 100)


def test_holding_whose_dividend_fetch_failed_is_uncovered_and_excluded_from_totals(
    authed_client: TestClient, db_session: Session, test_user: User, install_dividends
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    _hold(db_session, test_user, "ETF", "SIX", "CHF")
    install_dividends({"PAY": TrailingDividend(per_share=2.0, currency="USD")})

    body = authed_client.get("/portfolio-dividends").json()

    etf = _row(body, "ETF")
    assert etf["annualDividendPerShareNative"] is None
    assert etf["annualDividendNative"] is None
    assert etf["annualDividendCHF"] is None
    assert etf["dividendYieldPct"] is None
    assert body["uncoveredTickers"] == ["ETF"]
    assert body["totalAnnualDividendCHF"] == pytest.approx(18.0)
    assert body["portfolioDividendYieldPct"] == pytest.approx(2.0)
    assert body["coveredPercent"] == pytest.approx(900.0 / (900.0 + 800.0) * 100)


def test_gbp_holding_dividend_is_converted_with_the_gbp_fx_rate(
    authed_client: TestClient, db_session: Session, test_user: User, install_dividends
) -> None:
    _hold(db_session, test_user, "UKCO", "LON", "GBP")
    install_dividends({"UKCO.L": TrailingDividend(per_share=1.0, currency="GBP")})

    row = _row(authed_client.get("/portfolio-dividends").json(), "UKCO")

    assert row["dividendYieldPct"] == pytest.approx(4.0)
    assert row["annualDividendCHF"] == pytest.approx(11.0)


def test_portfolio_totals_sum_covered_holdings_across_currencies(
    authed_client: TestClient, db_session: Session, test_user: User, install_dividends
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    _hold(db_session, test_user, "UKCO", "LON", "GBP")
    install_dividends({
        "PAY": TrailingDividend(per_share=2.0, currency="USD"),
        "UKCO.L": TrailingDividend(per_share=1.0, currency="GBP"),
    })

    body = authed_client.get("/portfolio-dividends").json()

    covered_market_value_chf = 900.0 + 275.0
    assert body["totalAnnualDividendCHF"] == pytest.approx(18.0 + 11.0)
    assert body["portfolioDividendYieldPct"] == pytest.approx(29.0 / covered_market_value_chf * 100)
    assert body["coveredPercent"] == pytest.approx(100.0)
    assert body["priceErrors"] == []


def test_holding_listed_in_another_currency_than_the_holding_is_uncovered(
    authed_client: TestClient, db_session: Session, test_user: User, install_dividends
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    install_dividends({"PAY": TrailingDividend(per_share=2.0, currency="EUR")})

    body = authed_client.get("/portfolio-dividends").json()

    row = _row(body, "PAY")
    assert row["annualDividendCHF"] is None
    assert row["dividendYieldPct"] is None
    assert body["uncoveredTickers"] == ["PAY"]
    assert body["totalAnnualDividendCHF"] == 0.0


def test_holding_with_failed_price_appears_only_in_price_errors(
    authed_client: TestClient, db_session: Session, test_user: User, install_dividends, monkeypatch
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    install_dividends({"PAY": TrailingDividend(per_share=2.0, currency="USD")})

    def no_quote(symbol: str, force_refresh: bool = False) -> PriceQuote:
        raise RuntimeError("no quote")

    monkeypatch.setattr("app.services.portfolio_rollup_service.fetch_current_price", no_quote)
    body = authed_client.get("/portfolio-dividends").json()

    assert body["priceErrors"] == [{"ticker": "PAY", "error": "no quote"}]
    assert body["tickers"] == []
    assert body["uncoveredTickers"] == []


def test_empty_portfolio_has_no_yield_and_zero_coverage(
    authed_client: TestClient, install_dividends
) -> None:
    install_dividends({})

    body = authed_client.get("/portfolio-dividends").json()

    assert body["tickers"] == []
    assert body["totalAnnualDividendCHF"] == 0.0
    assert body["portfolioDividendYieldPct"] is None
    assert body["coveredPercent"] == 0.0


def test_response_uses_the_frontend_camel_case_keys(
    authed_client: TestClient, db_session: Session, test_user: User, install_dividends
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    install_dividends({"PAY": TrailingDividend(per_share=2.0, currency="USD")})

    body = authed_client.get("/portfolio-dividends").json()

    assert set(body) == {
        "tickers", "totalAnnualDividendCHF", "portfolioDividendYieldPct",
        "coveredPercent", "uncoveredTickers", "priceErrors",
    }
    assert set(body["tickers"][0]) == {
        "ticker", "nativeCurrency", "annualDividendPerShareNative",
        "annualDividendNative", "annualDividendCHF", "dividendYieldPct",
    }


def test_requires_authentication(unauthenticated_client: TestClient) -> None:
    assert unauthenticated_client.get("/portfolio-dividends").status_code == 401


def test_returns_429_after_exceeding_the_per_route_limit(authed_client: TestClient, install_dividends) -> None:
    install_dividends({})
    for _ in range(DIVIDENDS_PER_MINUTE):
        assert authed_client.get("/portfolio-dividends").status_code == 200

    assert authed_client.get("/portfolio-dividends").status_code == 429
