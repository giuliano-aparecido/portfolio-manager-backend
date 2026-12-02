from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_authenticated_user_id
from app.exceptions import AppError, NotFoundError
from app.models import PassiveInvestment, PassiveTransaction
from app.schemas.passive import PassiveTransactionCreateRequest, PassiveTransactionOut, PassiveTransactionUpdateRequest
from app.services.ledger import PassiveLedgerTxn, validate_cash_ledger_integrity
from app.services.locking import lock_passive_investment
from app.services.validation import (
    DEFAULT_PASSIVE_CURRENCY,
    PASSIVE_TXN_TYPES,
    is_valid_passive_txn_type,
    parse_currency_or_default,
)
from app.utils import parse_date, parse_int_id, to_number

router = APIRouter(prefix="/passive-investments/{investment_id}/transactions", tags=["passive-transactions"])


def _to_ledger_txn(t: PassiveTransaction) -> PassiveLedgerTxn:
    return PassiveLedgerTxn(date=t.date, type=t.type, amount_native=t.amount_native, currency=t.currency, id=t.id)


def _parse_transaction_fields(body, default_currency: str) -> dict:
    txn_type = (body.type or "").strip().upper()
    if not is_valid_passive_txn_type(txn_type):
        raise AppError(400, f"type must be one of: {', '.join(PASSIVE_TXN_TYPES)}")
    date = parse_date(body.date)
    if date is None:
        raise AppError(400, "date is invalid")
    currency = parse_currency_or_default(body.currency, default_currency)
    amount_native = to_number(body.amount_native)
    if amount_native is None or amount_native <= 0:
        raise AppError(400, "amountNative must be a positive number")
    notes = (body.notes or "").strip() or None
    return {"type": txn_type, "date": date, "currency": currency, "amount_native": amount_native, "notes": notes}


def _chronological_transactions_query(db: Session, investment_id: int):
    return (
        db.query(PassiveTransaction)
        .filter(PassiveTransaction.passive_investment_id == investment_id)
        .order_by(PassiveTransaction.date.asc(), PassiveTransaction.id.asc())
    )


def _assert_ledger_stays_valid(
    other_txns: list[PassiveTransaction], fields: dict, candidate_id: int | None = None
) -> None:
    candidate = PassiveLedgerTxn(
        date=fields["date"],
        type=fields["type"],
        amount_native=fields["amount_native"],
        currency=fields["currency"],
        id=candidate_id,
    )
    validation = validate_cash_ledger_integrity([_to_ledger_txn(t) for t in other_txns] + [candidate])
    if not validation["valid"]:
        raise AppError(400, validation["error"])


def _require_owned_investment(db: Session, investment_id: int, user_id: str) -> None:
    investment = (
        db.query(PassiveInvestment)
        .filter(PassiveInvestment.id == investment_id, PassiveInvestment.user_id == user_id)
        .first()
    )
    if investment is None:
        raise NotFoundError("Passive investment not found")


@router.post("", response_model=PassiveTransactionOut, status_code=201)
def create_passive_transaction(
    investment_id: str,
    body: PassiveTransactionCreateRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_authenticated_user_id),
) -> PassiveTransaction:
    inv_id = parse_int_id(investment_id)
    _require_owned_investment(db, inv_id, user_id)
    fields = _parse_transaction_fields(body, DEFAULT_PASSIVE_CURRENCY)

    # See app/services/locking.py — acquired before the "existing rows"
    # read so a second concurrent request blocks until this one commits,
    # then validates against its committed write instead of a stale snapshot.
    lock_passive_investment(db, inv_id)

    existing_txns = _chronological_transactions_query(db, inv_id).all()
    _assert_ledger_stays_valid(existing_txns, fields)

    row = PassiveTransaction(passive_investment_id=inv_id, **fields)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _get_owned_transaction(db: Session, investment_id: int, txn_id_str: str, user_id: str) -> PassiveTransaction:
    txn_id = parse_int_id(txn_id_str)
    existing = (
        db.query(PassiveTransaction)
        .join(PassiveInvestment)
        .filter(
            PassiveTransaction.id == txn_id,
            PassiveTransaction.passive_investment_id == investment_id,
            PassiveInvestment.user_id == user_id,
        )
        .first()
    )
    if existing is None:
        raise NotFoundError("Transaction not found")
    return existing


@router.put("/{txn_id}", response_model=PassiveTransactionOut)
def update_passive_transaction(
    investment_id: str,
    txn_id: str,
    body: PassiveTransactionUpdateRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_authenticated_user_id),
) -> PassiveTransaction:
    inv_id = parse_int_id(investment_id)
    existing_txn = _get_owned_transaction(db, inv_id, txn_id, user_id)
    fields = _parse_transaction_fields(body, existing_txn.currency)

    lock_passive_investment(db, inv_id)

    others = _chronological_transactions_query(db, inv_id).filter(PassiveTransaction.id != existing_txn.id).all()
    _assert_ledger_stays_valid(others, fields, existing_txn.id)

    for field, value in fields.items():
        setattr(existing_txn, field, value)
    db.commit()
    db.refresh(existing_txn)
    return existing_txn


@router.delete("/{txn_id}")
def delete_passive_transaction(
    investment_id: str,
    txn_id: str,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_authenticated_user_id),
) -> dict:
    inv_id = parse_int_id(investment_id)
    existing_txn = _get_owned_transaction(db, inv_id, txn_id, user_id)

    lock_passive_investment(db, inv_id)

    remaining = (
        db.query(PassiveTransaction)
        .filter(PassiveTransaction.passive_investment_id == inv_id, PassiveTransaction.id != existing_txn.id)
        .order_by(PassiveTransaction.date.asc(), PassiveTransaction.id.asc())
        .all()
    )
    validation = validate_cash_ledger_integrity([_to_ledger_txn(t) for t in remaining])
    if not validation["valid"]:
        raise AppError(400, f"Cannot delete: {validation['error']}")

    db.delete(existing_txn)
    db.commit()
    return {"success": True}
