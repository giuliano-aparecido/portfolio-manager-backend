from datetime import datetime, timezone

from app.services.ledger import (
    PassiveLedgerTxn,
    compute_net_balance_by_currency,
    validate_cash_ledger_integrity,
)


def txn(date_str: str, type_: str, amount_native: float, id: int | None = None, currency: str = "CHF") -> PassiveLedgerTxn:
    return PassiveLedgerTxn(
        date=datetime.fromisoformat(date_str).replace(tzinfo=timezone.utc),
        type=type_,
        amount_native=amount_native,
        currency=currency,
        id=id,
    )


def chf_balance(transactions: list[PassiveLedgerTxn]) -> float:
    return compute_net_balance_by_currency(transactions)["CHF"]


class TestSingleCurrencyNetBalance:
    def test_empty_returns_zero(self) -> None:
        assert compute_net_balance_by_currency([]).get("CHF", 0) == 0

    def test_single_deposit(self) -> None:
        assert chf_balance([txn("2024-01-01", "DEPOSIT", 1000)]) == 1000

    def test_deposit_and_withdrawal_nets_the_difference(self) -> None:
        result = chf_balance([txn("2024-01-01", "DEPOSIT", 1000), txn("2024-02-01", "WITHDRAWAL", 300)])
        assert result == 700

    def test_order_independent(self) -> None:
        a = [txn("2024-01-01", "DEPOSIT", 500), txn("2024-02-01", "WITHDRAWAL", 100), txn("2024-03-01", "DEPOSIT", 200)]
        b = [a[2], a[0], a[1]]
        assert chf_balance(a) == chf_balance(b) == 600


class TestComputeNetBalanceByCurrency:
    def test_empty_returns_empty_dict(self) -> None:
        assert compute_net_balance_by_currency([]) == {}

    def test_nets_each_currency_separately(self) -> None:
        result = compute_net_balance_by_currency(
            [
                txn("2024-01-01", "DEPOSIT", 1000, currency="CHF"),
                txn("2024-01-02", "DEPOSIT", 500, currency="USD"),
                txn("2024-02-01", "WITHDRAWAL", 300, currency="CHF"),
            ]
        )
        assert result == {"CHF": 700, "USD": 500}


class TestValidateCashLedgerIntegrity:
    def test_withdrawal_in_one_currency_cannot_be_covered_by_another_currency(self) -> None:
        result = validate_cash_ledger_integrity(
            [txn("2024-01-01", "DEPOSIT", 1000, currency="CHF"), txn("2024-02-01", "WITHDRAWAL", 100, currency="USD")]
        )
        assert result["valid"] is False
        assert "USD" in result["error"]

    def test_each_currency_may_withdraw_up_to_its_own_balance(self) -> None:
        result = validate_cash_ledger_integrity(
            [
                txn("2024-01-01", "DEPOSIT", 1000, currency="CHF"),
                txn("2024-01-01", "DEPOSIT", 200, currency="USD"),
                txn("2024-02-01", "WITHDRAWAL", 1000, currency="CHF"),
                txn("2024-02-01", "WITHDRAWAL", 200, currency="USD"),
            ]
        )
        assert result["valid"] is True

    def test_valid_deposit_then_smaller_withdrawal(self) -> None:
        result = validate_cash_ledger_integrity([txn("2024-01-01", "DEPOSIT", 1000), txn("2024-02-01", "WITHDRAWAL", 400)])
        assert result["valid"] is True

    def test_valid_withdrawal_to_exactly_zero(self) -> None:
        result = validate_cash_ledger_integrity([txn("2024-01-01", "DEPOSIT", 500), txn("2024-02-01", "WITHDRAWAL", 500)])
        assert result["valid"] is True

    def test_invalid_withdrawal_with_no_prior_deposit(self) -> None:
        result = validate_cash_ledger_integrity([txn("2024-01-01", "WITHDRAWAL", 100)])
        assert result["valid"] is False
        assert "error" in result

    def test_invalid_mid_sequence_even_if_final_net_is_positive(self) -> None:
        result = validate_cash_ledger_integrity(
            [
                txn("2024-01-01", "DEPOSIT", 100),
                txn("2024-02-01", "WITHDRAWAL", 200),
                txn("2024-03-01", "DEPOSIT", 500),
            ]
        )
        assert result["valid"] is False

    def test_sorts_by_date_before_checking_regardless_of_input_order(self) -> None:
        # Early WITHDRAWAL appears last in the input array, but is still
        # chronologically first and should still be caught as invalid.
        result = validate_cash_ledger_integrity(
            [txn("2024-03-01", "DEPOSIT", 500), txn("2024-01-01", "WITHDRAWAL", 100)]
        )
        assert result["valid"] is False

    def test_same_date_ties_broken_by_ascending_id_regardless_of_input_order(self) -> None:
        # A DEPOSIT (id=1) and a same-day WITHDRAWAL of that exact amount
        # (id=2) — chronologically the DEPOSIT must be applied first.
        # Passed in the REVERSE of id order here, simulating an unordered
        # DB fetch that happened to return the WITHDRAWAL row before the
        # DEPOSIT row. Before this fix, validate_cash_ledger_integrity only
        # sorted by date, so a same-date tie kept whatever order the caller
        # handed it — this would have applied the WITHDRAWAL first and
        # dipped the balance negative.
        withdrawal = txn("2024-01-01", "WITHDRAWAL", 500, id=2)
        deposit = txn("2024-01-01", "DEPOSIT", 500, id=1)

        result = validate_cash_ledger_integrity([withdrawal, deposit])

        assert result["valid"] is True

    def test_not_yet_persisted_candidate_sorts_after_existing_rows_on_same_date(self) -> None:
        existing_deposit = txn("2024-01-01", "DEPOSIT", 500, id=1)
        candidate_withdrawal = txn("2024-01-01", "WITHDRAWAL", 500)  # id=None

        # Candidate passed FIRST: a date-only stable sort would keep it there
        # and go negative; the id tiebreak must move it last.
        result = validate_cash_ledger_integrity([candidate_withdrawal, existing_deposit])

        assert result["valid"] is True
