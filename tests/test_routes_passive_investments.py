from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import PassiveInvestment, PassiveInvestmentCurrencyGainLoss, PassiveTransaction, User


def make_investment(db_session: Session, user: User, **overrides) -> PassiveInvestment:
    defaults = {"user_id": user.id, "name": "Emergency bucket", "type": "CASH", "currency": "CHF"}
    defaults.update(overrides)
    row = PassiveInvestment(**defaults)
    db_session.add(row)
    db_session.flush()
    return row


class TestCreateAndList:
    def test_creates_with_valid_input(self, authed_client: TestClient) -> None:
        response = authed_client.post("/passive-investments", json={"name": "Emergency bucket", "type": "cash", "currency": "chf"})
        assert response.status_code == 201
        body = response.json()
        assert body["type"] == "CASH"
        assert body["currency"] == "CHF"

    def test_returns_400_if_name_missing(self, authed_client: TestClient) -> None:
        response = authed_client.post("/passive-investments", json={"type": "CASH", "currency": "CHF"})
        assert response.status_code == 400
        assert "name is required" in response.json()["error"]

    def test_ignores_gain_loss_pct_sent_on_create(self, authed_client: TestClient, db_session: Session) -> None:
        response = authed_client.post(
            "/passive-investments",
            json={"name": "Test", "type": "CASH", "currency": "CHF", "gainLossByCurrency": [{"currency": "CHF", "gainLossPct": 12.5}]},
        )
        assert response.status_code == 201
        assert response.json()["gainLossByCurrency"] == []


class TestGetDetail:
    def test_returns_404_for_missing_investment(self, authed_client: TestClient) -> None:
        response = authed_client.get("/passive-investments/999999")
        assert response.status_code == 404

    def test_returns_400_for_non_numeric_id(self, authed_client: TestClient) -> None:
        response = authed_client.get("/passive-investments/abc")
        assert response.status_code == 400
        assert response.json()["error"] == "invalid id"

    def test_returns_detail_with_deposits(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        db_session.add(
            PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="DEPOSIT", date=datetime(2024, 1, 1, tzinfo=timezone.utc), amount_native=1000)
        )
        db_session.flush()

        response = authed_client.get(f"/passive-investments/{inv.id}")
        assert response.status_code == 200
        body = response.json()
        [balance] = body["balances"]
        assert balance["currency"] == "CHF"
        assert balance["costBasisNative"] == 1000
        assert balance["marketValueNative"] == 1000  # no gain/loss set -> equals cost basis
        assert body["recurringDeposit"] is None


def put_gain_loss(authed_client: TestClient, inv: PassiveInvestment, gain_loss_by_currency: list[dict] | None):
    body = {"name": inv.name, "type": inv.type, "currency": inv.currency}
    if gain_loss_by_currency is not None:
        body["gainLossByCurrency"] = gain_loss_by_currency
    return authed_client.put(f"/passive-investments/{inv.id}", json=body)


def add_gain_loss(db_session: Session, inv: PassiveInvestment, currency: str, pct: float | None) -> None:
    db_session.add(PassiveInvestmentCurrencyGainLoss(passive_investment_id=inv.id, currency=currency, gain_loss_pct=pct))
    db_session.flush()
    db_session.refresh(inv)


class TestUpdate:
    def test_stores_valid_gain_loss_pct_and_bumps_updated_at(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = put_gain_loss(authed_client, inv, [{"currency": "CHF", "gainLossPct": 5.3}])
        assert response.status_code == 200
        [entry] = response.json()["gainLossByCurrency"]
        assert entry["currency"] == "CHF"
        assert entry["gainLossPct"] == 5.3
        assert entry["gainLossUpdatedAt"] is not None

    def test_stores_separate_percentages_per_currency(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = put_gain_loss(
            authed_client, inv, [{"currency": "USD", "gainLossPct": 8}, {"currency": "chf", "gainLossPct": "2.5"}]
        )
        assert response.status_code == 200
        pct_by_currency = {e["currency"]: e["gainLossPct"] for e in response.json()["gainLossByCurrency"]}
        assert pct_by_currency == {"CHF": 2.5, "USD": 8}

    def test_rejects_gain_loss_pct_below_negative_100(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = put_gain_loss(authed_client, inv, [{"currency": "CHF", "gainLossPct": -150}])
        assert response.status_code == 400
        assert "-100" in response.json()["error"]

    def test_allows_exactly_negative_100(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = put_gain_loss(authed_client, inv, [{"currency": "CHF", "gainLossPct": -100}])
        assert response.status_code == 200

    def test_rejects_unknown_currency(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = put_gain_loss(authed_client, inv, [{"currency": "XXX", "gainLossPct": 1}])
        assert response.status_code == 400

    def test_rejects_the_same_currency_listed_twice(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = put_gain_loss(
            authed_client, inv, [{"currency": "CHF", "gainLossPct": 1}, {"currency": "CHF", "gainLossPct": 2}]
        )
        assert response.status_code == 400

    def test_does_not_bump_updated_at_when_unchanged(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        add_gain_loss(db_session, inv, "CHF", 5.0)
        response = put_gain_loss(authed_client, inv, [{"currency": "CHF", "gainLossPct": 5.0}])
        assert response.status_code == 200
        assert response.json()["gainLossByCurrency"][0]["gainLossUpdatedAt"] is None

    def test_bumps_updated_at_only_for_the_currency_that_changed(
        self, authed_client: TestClient, db_session: Session, test_user: User
    ) -> None:
        inv = make_investment(db_session, test_user)
        add_gain_loss(db_session, inv, "CHF", 5.0)
        add_gain_loss(db_session, inv, "USD", 3.0)
        response = put_gain_loss(
            authed_client, inv, [{"currency": "CHF", "gainLossPct": 5.0}, {"currency": "USD", "gainLossPct": 4.0}]
        )
        updated_at_by_currency = {e["currency"]: e["gainLossUpdatedAt"] for e in response.json()["gainLossByCurrency"]}
        assert updated_at_by_currency["CHF"] is None
        assert updated_at_by_currency["USD"] is not None

    def test_blank_or_null_clears_the_percentage(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        add_gain_loss(db_session, inv, "CHF", 5.0)
        add_gain_loss(db_session, inv, "USD", 3.0)
        response = put_gain_loss(
            authed_client, inv, [{"currency": "CHF", "gainLossPct": ""}, {"currency": "USD", "gainLossPct": None}]
        )
        assert [e["gainLossPct"] for e in response.json()["gainLossByCurrency"]] == [None, None]

    def test_omitting_gain_loss_by_currency_keeps_stored_percentages(
        self, authed_client: TestClient, db_session: Session, test_user: User
    ) -> None:
        inv = make_investment(db_session, test_user)
        add_gain_loss(db_session, inv, "CHF", 5.0)
        response = put_gain_loss(authed_client, inv, None)
        assert response.json()["gainLossByCurrency"][0]["gainLossPct"] == 5.0

    def test_currencies_not_listed_are_left_untouched(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        add_gain_loss(db_session, inv, "CHF", 5.0)
        response = put_gain_loss(authed_client, inv, [{"currency": "USD", "gainLossPct": 1}])
        pct_by_currency = {e["currency"]: e["gainLossPct"] for e in response.json()["gainLossByCurrency"]}
        assert pct_by_currency == {"CHF": 5.0, "USD": 1}


class TestDelete:
    def test_cascades_transactions(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        db_session.add(
            PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="DEPOSIT", date=datetime(2024, 1, 1, tzinfo=timezone.utc), amount_native=100)
        )
        db_session.flush()

        response = authed_client.delete(f"/passive-investments/{inv.id}")
        assert response.status_code == 200
        assert response.json()["success"] is True

        remaining = db_session.query(PassiveTransaction).filter(PassiveTransaction.passive_investment_id == inv.id).count()
        assert remaining == 0
