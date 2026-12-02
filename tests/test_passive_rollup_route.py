from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import PassiveInvestment, PassiveInvestmentCurrencyGainLoss, PassiveTransaction, User
from app.services.passive_rollup_service import compute_passive_rollup_with_flows

JAN_1 = datetime(2024, 1, 1, tzinfo=timezone.utc)
JAN_15 = datetime(2024, 1, 15, tzinfo=timezone.utc)


def add_deposit(db_session: Session, inv: PassiveInvestment, currency: str, amount: float, date: datetime = JAN_1) -> None:
    db_session.add(
        PassiveTransaction(
            passive_investment_id=inv.id, type="DEPOSIT", date=date, currency=currency, amount_native=amount
        )
    )


def make_investment(db_session: Session, user: User, name: str, currency: str = "CHF") -> PassiveInvestment:
    inv = PassiveInvestment(user_id=user.id, name=name, type="INVESTMENT_FUND", currency=currency)
    db_session.add(inv)
    db_session.flush()
    return inv


def report_gain_loss(db_session: Session, inv: PassiveInvestment, currency: str, pct: float) -> None:
    db_session.add(PassiveInvestmentCurrencyGainLoss(passive_investment_id=inv.id, currency=currency, gain_loss_pct=pct))
    db_session.flush()
    db_session.refresh(inv)


def stub_fx(monkeypatch, rates: dict[str, float]) -> None:
    def fake_fx(ccy: str, force_refresh: bool = False) -> float:
        if ccy not in rates:
            raise RuntimeError(f"No FX rate available for {ccy}")
        return rates[ccy]

    monkeypatch.setattr("app.services.passive_rollup_service.fetch_fx_rate_to_chf", fake_fx)



class TestPassiveRollupRoute:
    def test_computes_rollup_with_mocked_fx(self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch) -> None:
        inv = PassiveInvestment(user_id=test_user.id, name="Test", type="CASH", currency="USD")
        db_session.add(inv)
        db_session.flush()
        add_deposit(db_session, inv, "USD", 1000)
        db_session.flush()

        monkeypatch.setattr("app.services.passive_rollup_service.fetch_fx_rate_to_chf", lambda ccy, force_refresh=False: 0.9)

        response = authed_client.get("/passive-rollup")
        assert response.status_code == 200
        body = response.json()
        assert len(body["rows"]) == 1
        assert body["rows"][0]["costBasisCHF"] == 900
        assert body["totalMarketValueCHF"] == 900

    def test_fx_error_names_the_affected_investments(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        # Two USD investments and one CHF investment. USD's FX fetch fails;
        # CHF's succeeds. Both USD investments should be named in the
        # error — not just "USD failed", which gives no way to tell which
        # rows are missing from the totals below.
        usd_a = PassiveInvestment(user_id=test_user.id, name="USD Fund A", type="CASH", currency="USD")
        usd_b = PassiveInvestment(user_id=test_user.id, name="USD Fund B", type="CASH", currency="USD")
        chf_fund = PassiveInvestment(user_id=test_user.id, name="CHF Fund", type="CASH", currency="CHF")
        db_session.add_all([usd_a, usd_b, chf_fund])
        db_session.flush()
        add_deposit(db_session, chf_fund, "CHF", 500)
        add_deposit(db_session, usd_a, "USD", 100)
        add_deposit(db_session, usd_b, "USD", 100)
        db_session.flush()

        def fake_fx(ccy: str, force_refresh: bool = False) -> float:
            if ccy == "USD":
                raise RuntimeError("No FX rate available for USD")
            return 1.0

        monkeypatch.setattr("app.services.passive_rollup_service.fetch_fx_rate_to_chf", fake_fx)

        response = authed_client.get("/passive-rollup")
        assert response.status_code == 200
        body = response.json()
        assert [r["name"] for r in body["rows"]] == ["CHF Fund"]
        assert len(body["fxErrors"]) == 1
        assert body["fxErrors"][0]["currency"] == "USD"
        assert set(body["fxErrors"][0]["affectedInvestments"]) == {"USD Fund A", "USD Fund B"}

    def test_row_sums_currencies_at_their_own_rates_and_lists_them(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = make_investment(db_session, test_user, "IBKR")
        add_deposit(db_session, inv, "CHF", 1000)
        add_deposit(db_session, inv, "USD", 100)
        report_gain_loss(db_session, inv, "USD", 10)
        db_session.flush()
        stub_fx(monkeypatch, {"CHF": 1.0, "USD": 0.8})

        body = authed_client.get("/passive-rollup").json()

        [row] = body["rows"]
        assert row["currencies"] == ["CHF", "USD"]
        assert row["costBasisCHF"] == 1000 + 100 * 0.8
        assert row["marketValueCHF"] == 1000 + 110 * 0.8
        assert row["unrealizedGainCHF"] == 110 * 0.8 - 100 * 0.8
        assert body["totalMarketValueCHF"] == row["marketValueCHF"]

    def test_investment_is_dropped_and_reported_when_any_of_its_currencies_has_no_fx(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        mixed = make_investment(db_session, test_user, "Mixed")
        add_deposit(db_session, mixed, "CHF", 1000)
        add_deposit(db_session, mixed, "USD", 100)
        chf_only = make_investment(db_session, test_user, "Savings")
        add_deposit(db_session, chf_only, "CHF", 50)
        db_session.flush()
        stub_fx(monkeypatch, {"CHF": 1.0})

        body = authed_client.get("/passive-rollup").json()

        assert [r["name"] for r in body["rows"]] == ["Savings"]
        [fx_error] = body["fxErrors"]
        assert fx_error["currency"] == "USD"
        assert fx_error["affectedInvestments"] == ["Mixed"]

    def test_single_chf_investment_keeps_its_chf_totals(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = make_investment(db_session, test_user, "Savings")
        add_deposit(db_session, inv, "CHF", 1000)
        report_gain_loss(db_session, inv, "CHF", 5)
        db_session.flush()
        stub_fx(monkeypatch, {"CHF": 1.0})

        [row] = authed_client.get("/passive-rollup").json()["rows"]

        assert (row["currencies"], row["costBasisCHF"], row["marketValueCHF"]) == (["CHF"], 1000, 1050)

    def test_returns_all_zeros_for_empty_input(self, authed_client: TestClient) -> None:
        response = authed_client.get("/passive-rollup")
        assert response.status_code == 200
        body = response.json()
        assert body["rows"] == []
        assert body["totalCostBasisCHF"] == 0

    def test_refresh_query_param_is_threaded_through_as_force_refresh(
        self, authed_client: TestClient, monkeypatch
    ) -> None:
        received: dict = {}

        def fake_compute(db, user_id, *, force_refresh=False):
            received["force_refresh"] = force_refresh
            from app.schemas.passive import PassiveRollup

            return PassiveRollup(rows=[], fx_errors=[], total_cost_basis_chf=0, total_market_value_chf=0, total_unrealized_gain_chf=0)

        monkeypatch.setattr("app.routers.passive_rollup.compute_passive_rollup", fake_compute)

        authed_client.get("/passive-rollup")
        assert received["force_refresh"] is False

        authed_client.get("/passive-rollup?refresh=true")
        assert received["force_refresh"] is True

    def test_fx_fetch_thread_pool_is_capped_at_max_fetch_workers(
        self, authed_client: TestClient, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        from app.services.concurrency import MAX_FETCH_WORKERS

        currencies = [f"C{i:02d}" for i in range(MAX_FETCH_WORKERS + 2)]
        for i, ccy in enumerate(currencies):
            add_deposit(db_session, make_investment(db_session, test_user, f"Fund {i}", ccy), ccy, 10)
        db_session.flush()

        monkeypatch.setattr("app.services.passive_rollup_service.fetch_fx_rate_to_chf", lambda ccy, force_refresh=False: 1.0)

        seen_max_workers: list[int] = []
        real_thread_pool_executor = __import__("concurrent.futures", fromlist=["ThreadPoolExecutor"]).ThreadPoolExecutor

        class SpyThreadPoolExecutor(real_thread_pool_executor):
            def __init__(self, *args, max_workers=None, **kwargs):
                seen_max_workers.append(max_workers)
                super().__init__(*args, max_workers=max_workers, **kwargs)

        monkeypatch.setattr("app.services.passive_rollup_service.ThreadPoolExecutor", SpyThreadPoolExecutor)

        response = authed_client.get("/passive-rollup")
        assert response.status_code == 200
        assert len(currencies) > MAX_FETCH_WORKERS
        assert seen_max_workers == [MAX_FETCH_WORKERS]

    def test_unexpected_exception_returns_generic_message_not_the_raw_text(
        self, authed_client: TestClient, monkeypatch
    ) -> None:
        # This route has no expected-error case of its own (FX failures are
        # already caught per-currency inside compute_passive_rollup), so
        # anything reaching this handler is unexpected and must never leak
        # its raw message - e.g. a DB driver error can embed the connection
        # string.
        def raise_sensitive(db, user_id, force_refresh=False):
            raise ValueError("connection to server at postgresql://user:supersecret@host failed")

        monkeypatch.setattr("app.routers.passive_rollup.compute_passive_rollup", raise_sensitive)

        response = authed_client.get("/passive-rollup")
        assert response.status_code == 500
        assert response.json() == {"error": "Internal server error"}
        assert "supersecret" not in response.text


class TestPassiveRollupFlows:
    def test_flows_use_each_transactions_own_currency_rate_and_per_currency_terminal_value(
        self, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = make_investment(db_session, test_user, "IBKR")
        add_deposit(db_session, inv, "CHF", 1000, JAN_1)
        add_deposit(db_session, inv, "USD", 100, JAN_15)
        report_gain_loss(db_session, inv, "CHF", 10)
        report_gain_loss(db_session, inv, "USD", 20)
        stub_fx(monkeypatch, {"CHF": 1.0, "USD": 0.8})

        _, flows = compute_passive_rollup_with_flows(db_session, test_user.id)

        dated_flows = sorted(f for f in flows if f[0] in (JAN_1, JAN_15))
        assert dated_flows == [(JAN_1, -1000.0), (JAN_15, -100 * 0.8)]
        terminal_values = sorted(amount for date, amount in flows if date not in (JAN_1, JAN_15))
        assert terminal_values == [100 * 1.2 * 0.8, 1100.0]

    def test_currency_without_reported_gain_loss_stays_out_of_flows(
        self, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = make_investment(db_session, test_user, "IBKR")
        add_deposit(db_session, inv, "CHF", 1000, JAN_1)
        add_deposit(db_session, inv, "USD", 100, JAN_15)
        report_gain_loss(db_session, inv, "USD", 20)
        stub_fx(monkeypatch, {"CHF": 1.0, "USD": 0.8})

        _, flows = compute_passive_rollup_with_flows(db_session, test_user.id)

        assert [round(amount, 6) for _, amount in sorted(flows)] == [-80.0, 96.0]

    def test_investment_dropped_for_missing_fx_contributes_no_flows(
        self, db_session: Session, test_user: User, monkeypatch
    ) -> None:
        inv = make_investment(db_session, test_user, "IBKR")
        add_deposit(db_session, inv, "CHF", 1000, JAN_1)
        add_deposit(db_session, inv, "USD", 100, JAN_15)
        report_gain_loss(db_session, inv, "CHF", 10)
        stub_fx(monkeypatch, {"CHF": 1.0})

        _, flows = compute_passive_rollup_with_flows(db_session, test_user.id)

        assert flows == []
