from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PassiveInvestment(Base):
    """Cash accounts, pension funds, and investment funds. There's no live
    pricing here, and no independent way to value a pension/investment fund
    either (no ticker to look one up by) — so cost basis is just the net
    deposit/withdrawal balance from the PassiveTransaction ledger. Market
    value beyond that cost basis is optionally driven by a user-reported
    per-currency gain/loss % (PassiveInvestmentCurrencyGainLoss), since
    there's no live price to derive it from automatically. One investment
    can hold several currencies: each transaction and recurring rule
    carries its own, and `currency` here does not interpret any amount;
    a create request that omits the currency defaults to CHF.
    Multiple rows can share the same type, distinguished only by name
    (e.g. two different CASH entries).
    """

    __tablename__ = "passive_investments"
    __table_args__ = (Index("ix_passive_investments_user_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    name: Mapped[str] = mapped_column(String, nullable=False)
    type: Mapped[str] = mapped_column(String, nullable=False)  # CASH | PENSION_FUND | INVESTMENT_FUND | OTHER
    currency: Mapped[str] = mapped_column(String, nullable=False)
    notes: Mapped[str | None] = mapped_column(String, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="passive_investments")  # noqa: F821
    transactions: Mapped[list["PassiveTransaction"]] = relationship(  # noqa: F821
        back_populates="passive_investment", cascade="all, delete-orphan"
    )
    gain_loss_by_currency: Mapped[list["PassiveInvestmentCurrencyGainLoss"]] = relationship(  # noqa: F821
        back_populates="passive_investment",
        cascade="all, delete-orphan",
        order_by="PassiveInvestmentCurrencyGainLoss.currency",
    )
    recurring_deposit: Mapped["PassiveRecurringDeposit | None"] = relationship(  # noqa: F821
        back_populates="passive_investment", uselist=False, cascade="all, delete-orphan"
    )
