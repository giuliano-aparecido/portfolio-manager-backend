from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import PassiveInvestment, PassiveInvestmentCurrencyGainLoss, PassiveTransaction, User

JAN_1 = datetime(2024, 1, 1, tzinfo=timezone.utc)


def make_mixed_investment(db_session: Session, user: User) -> PassiveInvestment:
    inv = PassiveInvestment(user_id=user.id, name="IBKR", type="INVESTMENT_FUND", currency="CHF")
    inv.gain_loss_by_currency.append(PassiveInvestmentCurrencyGainLoss(currency="USD", gain_loss_pct=10.0))
    db_session.add(inv)
    db_session.flush()
    for currency, type_, amount in [("CHF", "DEPOSIT", 1000), ("USD", "DEPOSIT", 200), ("USD", "WITHDRAWAL", 100)]:
        db_session.add(
            PassiveTransaction(
                passive_investment_id=inv.id, type=type_, date=JAN_1, currency=currency, amount_native=amount
            )
        )
    db_session.flush()
    return inv


def stub_fx(monkeypatch, rates: dict[str, float]) -> None:
    def fake_fx(currency: str) -> float:
        if currency not in rates:
            raise RuntimeError(f"No FX rate available for {currency}")
        return rates[currency]

    monkeypatch.setattr("app.services.passive_detail.fetch_fx_rate_to_chf", fake_fx)


def balance_for(body: dict, currency: str) -> dict:
    return next(b for b in body["balances"] if b["currency"] == currency)


class TestMixedCurrencyDetail:
    def test_shows_each_currency_separately(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = make_mixed_investment(db_session, test_user)
        stub_fx(monkeypatch, {"CHF": 1.0, "USD": 0.8})

        body = authed_client.get(f"/passive-investments/{inv.id}").json()

        assert [b["currency"] for b in body["balances"]] == ["CHF", "USD"]
        chf, usd = balance_for(body, "CHF"), balance_for(body, "USD")
        assert (chf["costBasisNative"], chf["marketValueNative"], chf["gainLossPct"]) == (1000, 1000, None)
        assert (usd["costBasisNative"], usd["marketValueNative"], usd["unrealizedGainNative"]) == pytest.approx((100, 110, 10))
        assert usd["gainLossPct"] == 10.0
        assert usd["fxRateToCHF"] == 0.8
        assert (usd["costBasisCHF"], usd["marketValueCHF"], usd["unrealizedGainCHF"]) == pytest.approx((80, 88, 8))

    def test_top_level_chf_totals_sum_the_currencies_at_current_rates(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = make_mixed_investment(db_session, test_user)
        stub_fx(monkeypatch, {"CHF": 1.0, "USD": 0.8})

        body = authed_client.get(f"/passive-investments/{inv.id}").json()

        assert body["costBasisCHF"] == 1080
        assert body["marketValueCHF"] == pytest.approx(1088)
        assert body["unrealizedGainCHF"] == pytest.approx(8)

    def test_failed_fx_marks_only_that_currency_and_is_left_out_of_totals(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = make_mixed_investment(db_session, test_user)
        stub_fx(monkeypatch, {"CHF": 1.0})

        body = authed_client.get(f"/passive-investments/{inv.id}").json()

        chf, usd = balance_for(body, "CHF"), balance_for(body, "USD")
        assert chf["fxError"] is None
        assert "USD" in usd["fxError"]
        assert (usd["fxRateToCHF"], usd["costBasisCHF"], usd["marketValueCHF"]) == (None, None, None)
        assert usd["costBasisNative"] == 100
        assert body["costBasisCHF"] == 1000

    def test_transaction_rows_include_currency(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = make_mixed_investment(db_session, test_user)
        stub_fx(monkeypatch, {"CHF": 1.0, "USD": 0.8})

        body = authed_client.get(f"/passive-investments/{inv.id}").json()

        assert sorted(t["currency"] for t in body["transactions"]) == ["CHF", "USD", "USD"]

    def test_investment_without_transactions_has_no_balances(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = PassiveInvestment(user_id=test_user.id, name="Empty", type="CASH", currency="CHF")
        db_session.add(inv)
        db_session.flush()
        stub_fx(monkeypatch, {})

        body = authed_client.get(f"/passive-investments/{inv.id}").json()

        assert (body["balances"], body["costBasisCHF"]) == ([], 0)
