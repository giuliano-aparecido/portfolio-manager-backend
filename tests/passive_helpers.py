from sqlalchemy.orm import Session

from app.models import PassiveInvestment, PassiveInvestmentCurrencyGainLoss


def add_gain_loss(db_session: Session, inv: PassiveInvestment, currency: str, pct: float | None) -> None:
    db_session.add(PassiveInvestmentCurrencyGainLoss(passive_investment_id=inv.id, currency=currency, gain_loss_pct=pct))
    db_session.flush()
    db_session.refresh(inv)
