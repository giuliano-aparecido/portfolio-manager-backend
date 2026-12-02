from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import PassiveInvestment, PassiveTransaction, User


def make_investment(db_session: Session, user: User) -> PassiveInvestment:
    inv = PassiveInvestment(user_id=user.id, name="Emergency bucket", type="CASH", currency="CHF")
    db_session.add(inv)
    db_session.flush()
    return inv


class TestCreatePassiveTransaction:
    def test_creates_deposit(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = authed_client.post(
            f"/passive-investments/{inv.id}/transactions", json={"type": "deposit", "date": "2024-01-01", "amountNative": 1000}
        )
        assert response.status_code == 201
        assert response.json()["type"] == "DEPOSIT"

    def test_currency_defaults_to_chf_when_omitted(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = authed_client.post(
            f"/passive-investments/{inv.id}/transactions", json={"type": "DEPOSIT", "date": "2024-01-01", "amountNative": 10}
        )
        assert response.json()["currency"] == "CHF"

    def test_stores_the_given_currency_normalised_to_upper_case(
        self, authed_client: TestClient, db_session: Session, test_user: User
    ) -> None:
        inv = make_investment(db_session, test_user)
        response = authed_client.post(
            f"/passive-investments/{inv.id}/transactions",
            json={"type": "DEPOSIT", "date": "2024-01-01", "amountNative": 10, "currency": "usd"},
        )
        assert response.status_code == 201
        assert response.json()["currency"] == "USD"

    def test_returns_400_for_unknown_currency(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = authed_client.post(
            f"/passive-investments/{inv.id}/transactions",
            json={"type": "DEPOSIT", "date": "2024-01-01", "amountNative": 10, "currency": "XXX"},
        )
        assert response.status_code == 400
        assert "currency must be one of" in response.json()["error"]

    def test_chf_deposit_does_not_cover_a_usd_withdrawal(
        self, authed_client: TestClient, db_session: Session, test_user: User
    ) -> None:
        inv = make_investment(db_session, test_user)
        db_session.add(PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="DEPOSIT", date=datetime(2024, 1, 1, tzinfo=timezone.utc), amount_native=1000))
        db_session.flush()
        response = authed_client.post(
            f"/passive-investments/{inv.id}/transactions",
            json={"type": "WITHDRAWAL", "date": "2024-02-01", "amountNative": 10, "currency": "USD"},
        )
        assert response.status_code == 400
        assert "USD balance negative" in response.json()["error"]

    def test_returns_400_when_withdrawal_exceeds_balance(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        response = authed_client.post(
            f"/passive-investments/{inv.id}/transactions", json={"type": "WITHDRAWAL", "date": "2024-01-01", "amountNative": 100}
        )
        assert response.status_code == 400
        assert "would bring the CHF balance negative" in response.json()["error"]

    def test_returns_404_for_unowned_investment(self, authed_client: TestClient) -> None:
        response = authed_client.post(
            "/passive-investments/999999/transactions", json={"type": "DEPOSIT", "date": "2024-01-01", "amountNative": 100}
        )
        assert response.status_code == 404


class TestUpdateAndDeletePassiveTransaction:
    def test_delete_blocked_when_it_would_break_a_later_withdrawal(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        deposit = PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="DEPOSIT", date=datetime(2024, 1, 1, tzinfo=timezone.utc), amount_native=100)
        db_session.add(deposit)
        db_session.add(PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="WITHDRAWAL", date=datetime(2024, 2, 1, tzinfo=timezone.utc), amount_native=100))
        db_session.flush()

        response = authed_client.delete(f"/passive-investments/{inv.id}/transactions/{deposit.id}")
        assert response.status_code == 400
        assert "Cannot delete" in response.json()["error"]

    def test_update_succeeds(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        deposit = PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="DEPOSIT", date=datetime(2024, 1, 1, tzinfo=timezone.utc), amount_native=100)
        db_session.add(deposit)
        db_session.flush()

        response = authed_client.put(
            f"/passive-investments/{inv.id}/transactions/{deposit.id}",
            json={"type": "DEPOSIT", "date": "2024-01-02", "amountNative": 200},
        )
        assert response.status_code == 200
        assert response.json()["amountNative"] == 200

    def test_update_can_change_currency(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        txn = PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="DEPOSIT", date=datetime(2024, 1, 1, tzinfo=timezone.utc), amount_native=100)
        db_session.add(txn)
        db_session.flush()
        response = authed_client.put(
            f"/passive-investments/{inv.id}/transactions/{txn.id}",
            json={"type": "DEPOSIT", "date": "2024-01-01", "amountNative": 100, "currency": "USD"},
        )
        assert response.json()["currency"] == "USD"

    def test_update_keeps_existing_currency_when_omitted(self, authed_client: TestClient, db_session: Session, test_user: User) -> None:
        inv = make_investment(db_session, test_user)
        txn = PassiveTransaction(currency="USD", passive_investment_id=inv.id, type="DEPOSIT", date=datetime(2024, 1, 1, tzinfo=timezone.utc), amount_native=100)
        db_session.add(txn)
        db_session.flush()
        response = authed_client.put(
            f"/passive-investments/{inv.id}/transactions/{txn.id}",
            json={"type": "DEPOSIT", "date": "2024-01-01", "amountNative": 150},
        )
        assert response.json()["currency"] == "USD"

    def test_cannot_delete_a_deposit_that_covers_a_later_same_currency_withdrawal(
        self, authed_client: TestClient, db_session: Session, test_user: User
    ) -> None:
        inv = make_investment(db_session, test_user)
        usd_deposit = PassiveTransaction(currency="USD", passive_investment_id=inv.id, type="DEPOSIT", date=datetime(2024, 1, 1, tzinfo=timezone.utc), amount_native=100)
        db_session.add_all([
            usd_deposit,
            PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="DEPOSIT", date=datetime(2024, 1, 1, tzinfo=timezone.utc), amount_native=500),
            PassiveTransaction(currency="USD", passive_investment_id=inv.id, type="WITHDRAWAL", date=datetime(2024, 2, 1, tzinfo=timezone.utc), amount_native=100),
        ])
        db_session.flush()
        response = authed_client.delete(f"/passive-investments/{inv.id}/transactions/{usd_deposit.id}")
        assert response.status_code == 400

    def test_update_validates_the_edited_row_at_its_own_position_among_same_date_rows(
        self, authed_client: TestClient, db_session: Session, test_user: User
    ) -> None:
        inv = make_investment(db_session, test_user)
        same_day = datetime(2024, 1, 1, tzinfo=timezone.utc)
        first = PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="DEPOSIT", date=same_day, amount_native=100)
        db_session.add(first)
        db_session.flush()
        db_session.add(PassiveTransaction(currency="CHF", passive_investment_id=inv.id, type="DEPOSIT", date=same_day, amount_native=500))
        db_session.flush()

        # Turning the FIRST same-day row into a 300 withdrawal goes negative
        # at its real position (before the 500 deposit). If the candidate
        # were treated as unsaved it would sort last and wrongly pass.
        response = authed_client.put(
            f"/passive-investments/{inv.id}/transactions/{first.id}",
            json={"type": "WITHDRAWAL", "date": "2024-01-01", "amountNative": 300},
        )
        assert response.status_code == 400
        assert "negative" in response.json()["error"]
