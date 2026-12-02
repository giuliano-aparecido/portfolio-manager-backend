from datetime import datetime

from fastapi import APIRouter, Depends
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_authenticated_user_id
from app.exceptions import AppError, NotFoundError
from app.models import PassiveInvestment, PassiveRecurringDeposit
from app.schemas.passive import RecurringDepositCreateRequest, RecurringDepositOut, RecurringDepositUpdateRequest
from app.services.validation import (
    DEFAULT_PASSIVE_CURRENCY,
    RECURRING_FREQUENCIES,
    is_valid_recurring_frequency,
    parse_currency_or_default,
)
from app.utils import parse_date, parse_int_id, to_number

router = APIRouter(prefix="/passive-investments/{investment_id}/recurring-deposit", tags=["passive-recurring-deposit"])


def _parse_and_validate(body, default_currency: str = DEFAULT_PASSIVE_CURRENCY) -> dict:
    currency = parse_currency_or_default(body.currency, default_currency)
    amount_native = to_number(body.amount_native)
    if amount_native is None or amount_native <= 0:
        raise AppError(400, "amountNative must be a positive number")

    frequency = (body.frequency or "").strip().upper()
    if not is_valid_recurring_frequency(frequency):
        raise AppError(400, f"frequency must be one of: {', '.join(RECURRING_FREQUENCIES)}")

    start_date = parse_date(body.start_date)
    if start_date is None:
        raise AppError(400, "startDate is invalid")

    end_date = _parse_end_date(body.end_date, start_date)
    notes = (body.notes or "").strip() or None

    return {"currency": currency, "amount_native": amount_native, "frequency": frequency, "start_date": start_date, "end_date": end_date, "notes": notes}


def _parse_end_date(raw: str | None, start_date: datetime) -> datetime | None:
    if not raw:
        return None
    end_date = parse_date(raw)
    if end_date is None:
        raise AppError(400, "endDate is invalid")
    if end_date < start_date:
        raise AppError(400, "endDate must be on or after startDate")
    return end_date


def _get_owned_investment(db: Session, investment_id: int, user_id: str) -> PassiveInvestment:
    investment = db.query(PassiveInvestment).filter(PassiveInvestment.id == investment_id, PassiveInvestment.user_id == user_id).first()
    if investment is None:
        raise NotFoundError("Passive investment not found")
    return investment


@router.post("", response_model=RecurringDepositOut, status_code=201)
def create_recurring_deposit(
    investment_id: str,
    body: RecurringDepositCreateRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_authenticated_user_id),
) -> PassiveRecurringDeposit:
    inv_id = parse_int_id(investment_id)
    _get_owned_investment(db, inv_id, user_id)

    existing_rule = db.query(PassiveRecurringDeposit).filter(PassiveRecurringDeposit.passive_investment_id == inv_id).first()
    if existing_rule is not None:
        raise AppError(409, "A recurring deposit rule already exists for this investment")

    parsed = _parse_and_validate(body)
    row = PassiveRecurringDeposit(passive_investment_id=inv_id, last_generated_date=None, **parsed)
    db.add(row)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "uq_passive_recurring_deposits_passive_investment_id" in str(exc.orig):
            raise AppError(409, "A recurring deposit rule already exists for this investment") from exc
        raise AppError(500, "Failed to create recurring deposit") from exc
    db.refresh(row)
    return row


@router.put("", response_model=RecurringDepositOut)
def update_recurring_deposit(
    investment_id: str,
    body: RecurringDepositUpdateRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_authenticated_user_id),
) -> PassiveRecurringDeposit:
    inv_id = parse_int_id(investment_id)
    _get_owned_investment(db, inv_id, user_id)

    existing_rule = db.query(PassiveRecurringDeposit).filter(PassiveRecurringDeposit.passive_investment_id == inv_id).first()
    if existing_rule is None:
        raise NotFoundError("No recurring deposit rule exists for this investment")

    parsed = _parse_and_validate(body, default_currency=existing_rule.currency)
    # lastGeneratedDate is deliberately never written here — the catch-up
    # scan always filters by comparing actual occurrence timestamps to it,
    # so it stays correct even after startDate/frequency change underneath it.
    existing_rule.currency = parsed["currency"]
    existing_rule.amount_native = parsed["amount_native"]
    existing_rule.frequency = parsed["frequency"]
    existing_rule.start_date = parsed["start_date"]
    existing_rule.end_date = parsed["end_date"]
    existing_rule.notes = parsed["notes"]
    db.commit()
    db.refresh(existing_rule)
    return existing_rule


@router.delete("")
def delete_recurring_deposit(
    investment_id: str,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_authenticated_user_id),
) -> dict:
    inv_id = parse_int_id(investment_id)
    _get_owned_investment(db, inv_id, user_id)

    existing_rule = db.query(PassiveRecurringDeposit).filter(PassiveRecurringDeposit.passive_investment_id == inv_id).first()
    if existing_rule is None:
        raise NotFoundError("No recurring deposit rule exists for this investment")

    # No FK from PassiveTransaction to this model — deleting the rule
    # cannot touch already-generated deposits.
    db.delete(existing_rule)
    db.commit()
    return {"success": True}
