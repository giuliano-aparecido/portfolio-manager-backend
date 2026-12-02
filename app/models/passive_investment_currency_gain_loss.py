from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class PassiveInvestmentCurrencyGainLoss(Base):
    """User-reported gain/loss % for one currency of a PassiveInvestment.
    No row for a currency means nothing entered yet: market value then
    equals cost basis (zero gain).
    """

    __tablename__ = "passive_currency_gain_loss"
    __table_args__ = (UniqueConstraint("passive_investment_id", "currency"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    passive_investment_id: Mapped[int] = mapped_column(
        ForeignKey("passive_investments.id", ondelete="CASCADE", name="fk_passive_currency_gain_loss_investment"), nullable=False
    )
    currency: Mapped[str] = mapped_column(String, nullable=False)
    gain_loss_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Set only when gain_loss_pct actually changes, not on every save.
    gain_loss_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    passive_investment: Mapped["PassiveInvestment"] = relationship(back_populates="gain_loss_by_currency")  # noqa: F821
