"""GET /portfolio-dividends: forward annual dividend and yield per open
holding, from the cached fundamentals' dividend_rate, against seeded
Postgres data with mocked live prices/FX and a fake fundamentals provider.
"""

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.services.fundamentals.cache as cache_module
from app.dependencies.auth import get_authenticated_user_id
from app.exceptions import UnauthorizedError
from app.main import app
from app.models import PortfolioTransaction, TickerMetadata, User
from app.services.fundamentals.base import FundamentalsData, FundamentalsUnavailable
from app.services.price_service import PriceQuote

PRICE_BY_SYMBOL = {"PAY": 100.0, "NOPAY": 50.0, "ETF.SW": 80.0, "UKCO.L": 25.0}
FX_TO_CHF_BY_CURRENCY = {"USD": 0.9, "CHF": 1.0, "GBP": 1.1}
SHARES = 10.0


DIVIDENDS_PER_MINUTE = 20


class FakeProvider:
    name = "yahoo"

    def __init__(self, *fundamentals: FundamentalsData, unavailable: set[str] = frozenset()) -> None:
        self._fundamentals_by_symbol = {f.symbol: f for f in fundamentals}
        self._unavailable = set(unavailable)

    def fetch(self, symbol: str) -> FundamentalsData:
        if symbol in self._unavailable:
            raise FundamentalsUnavailable("no fundamentals for an ETF")
        return self._fundamentals_by_symbol[symbol]


def _equity(symbol: str, dividend_rate: float | None, **overrides) -> FundamentalsData:
    return FundamentalsData(symbol=symbol, sector="Technology", dividend_rate=dividend_rate, **overrides)


def _quote(symbol: str, force_refresh: bool = False) -> PriceQuote:
    return PriceQuote(
        price=PRICE_BY_SYMBOL[symbol], currency="X", timestamp=datetime.now(timezone.utc), source="yahoo",
        daily_change_percent=0.0, daily_change=0.0,
    )


@pytest.fixture
def install_provider(monkeypatch):
    monkeypatch.setattr("app.services.portfolio_rollup_service.fetch_current_price", _quote)
    monkeypatch.setattr(
        "app.services.portfolio_rollup_service.fetch_fx_rate_to_chf",
        lambda currency, force_refresh=False: FX_TO_CHF_BY_CURRENCY[currency],
    )

    def install(provider: FakeProvider) -> None:
        monkeypatch.setattr(cache_module, "get_fundamentals_provider", lambda: provider)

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
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    install_provider(FakeProvider(_equity("PAY", 2.0)))

    row = _row(authed_client.get("/portfolio-dividends").json(), "PAY")

    assert row["nativeCurrency"] == "USD"
    assert row["annualDividendPerShareNative"] == pytest.approx(2.0)
    assert row["annualDividendNative"] == pytest.approx(20.0)
    assert row["annualDividendCHF"] == pytest.approx(18.0)
    assert row["dividendYieldPct"] == pytest.approx(2.0)


def test_equity_without_rate_or_yield_is_a_non_payer_that_dilutes_portfolio_yield(
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    _hold(db_session, test_user, "NOPAY", "NASDAQ", "USD")
    install_provider(FakeProvider(_equity("PAY", 2.0), _equity("NOPAY", None)))

    body = authed_client.get("/portfolio-dividends").json()

    nopay = _row(body, "NOPAY")
    assert nopay["annualDividendPerShareNative"] == 0.0
    assert nopay["annualDividendNative"] == 0.0
    assert nopay["annualDividendCHF"] == 0.0
    assert nopay["dividendYieldPct"] == 0.0
    assert body["uncoveredTickers"] == []
    assert body["portfolioDividendYieldPct"] == pytest.approx(18.0 / (900.0 + 450.0) * 100)


def test_holding_without_fundamentals_is_uncovered_and_excluded_from_totals(
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    _hold(db_session, test_user, "ETF", "SIX", "CHF")
    install_provider(FakeProvider(_equity("PAY", 2.0), unavailable={"ETF.SW"}))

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
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "UKCO", "LON", "GBP")
    install_provider(FakeProvider(_equity("UKCO.L", 1.0)))

    row = _row(authed_client.get("/portfolio-dividends").json(), "UKCO")

    assert row["dividendYieldPct"] == pytest.approx(4.0)
    assert row["annualDividendCHF"] == pytest.approx(11.0)


def test_portfolio_totals_sum_covered_holdings_across_currencies(
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    _hold(db_session, test_user, "UKCO", "LON", "GBP")
    install_provider(FakeProvider(_equity("PAY", 2.0), _equity("UKCO.L", 1.0)))

    body = authed_client.get("/portfolio-dividends").json()

    covered_market_value_chf = 900.0 + 275.0
    assert body["totalAnnualDividendCHF"] == pytest.approx(18.0 + 11.0)
    assert body["portfolioDividendYieldPct"] == pytest.approx(29.0 / covered_market_value_chf * 100)
    assert body["coveredPercent"] == pytest.approx(100.0)
    assert body["priceErrors"] == []


def _assert_uncovered(body: dict, ticker: str) -> None:
    row = _row(body, ticker)
    assert row["annualDividendCHF"] is None
    assert row["dividendYieldPct"] is None
    assert ticker in body["uncoveredTickers"]


def test_missing_rate_with_a_reported_yield_is_uncovered_not_a_non_payer(
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "NOPAY", "NASDAQ", "USD")
    install_provider(FakeProvider(_equity("NOPAY", None, dividend_yield=1.5)))

    _assert_uncovered(authed_client.get("/portfolio-dividends").json(), "NOPAY")


def test_missing_rate_without_a_sector_is_uncovered_since_funds_often_omit_it(
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "NOPAY", "NASDAQ", "USD")
    install_provider(FakeProvider(FundamentalsData(symbol="NOPAY")))

    _assert_uncovered(authed_client.get("/portfolio-dividends").json(), "NOPAY")


def test_fundamentals_quoted_in_another_currency_are_uncovered(
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    install_provider(FakeProvider(_equity("PAY", 2.0, currency="EUR")))

    body = authed_client.get("/portfolio-dividends").json()

    _assert_uncovered(body, "PAY")
    assert body["totalAnnualDividendCHF"] == 0.0


def test_fundamentals_in_the_holding_currency_are_covered(
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    install_provider(FakeProvider(_equity("PAY", 2.0, currency="USD")))

    assert _row(authed_client.get("/portfolio-dividends").json(), "PAY")["annualDividendCHF"] == pytest.approx(18.0)


def test_holding_with_failed_price_appears_only_in_price_errors(
    authed_client: TestClient, db_session: Session, test_user: User, install_provider, monkeypatch
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    install_provider(FakeProvider(_equity("PAY", 2.0)))

    def no_quote(symbol: str, force_refresh: bool = False) -> PriceQuote:
        raise RuntimeError("no quote")

    monkeypatch.setattr("app.services.portfolio_rollup_service.fetch_current_price", no_quote)
    body = authed_client.get("/portfolio-dividends").json()

    assert body["priceErrors"] == [{"ticker": "PAY", "error": "no quote"}]
    assert body["tickers"] == []
    assert body["uncoveredTickers"] == []


def test_empty_portfolio_has_no_yield_and_zero_coverage(
    authed_client: TestClient, install_provider
) -> None:
    install_provider(FakeProvider())

    body = authed_client.get("/portfolio-dividends").json()

    assert body["tickers"] == []
    assert body["totalAnnualDividendCHF"] == 0.0
    assert body["portfolioDividendYieldPct"] is None
    assert body["coveredPercent"] == 0.0


def test_response_uses_the_frontend_camel_case_keys(
    authed_client: TestClient, db_session: Session, test_user: User, install_provider
) -> None:
    _hold(db_session, test_user, "PAY", "NASDAQ", "USD")
    install_provider(FakeProvider(_equity("PAY", 2.0)))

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


def test_returns_429_after_exceeding_the_per_route_limit(authed_client: TestClient, install_provider) -> None:
    install_provider(FakeProvider())
    for _ in range(DIVIDENDS_PER_MINUTE):
        assert authed_client.get("/portfolio-dividends").status_code == 200

    assert authed_client.get("/portfolio-dividends").status_code == 429
