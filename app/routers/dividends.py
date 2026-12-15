import logging

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_authenticated_user_id
from app.exceptions import AppError
from app.rate_limiter import limiter
from app.schemas.portfolio import PortfolioDividends
from app.services.dividend_service import compute_portfolio_dividends

logger = logging.getLogger(__name__)

router = APIRouter(tags=["portfolio-dividends"])


# Tighter than the default because a call can trigger Yahoo dividend-history
# fetches; loose enough for two auto-refreshing pages.
@router.get("/portfolio-dividends", response_model=PortfolioDividends)
@limiter.limit("20/minute")
def get_portfolio_dividends(
    request: Request,
    refresh: bool = False,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_authenticated_user_id),
) -> PortfolioDividends:
    try:
        return compute_portfolio_dividends(db, user_id, force_refresh=refresh)
    except RuntimeError as exc:
        # Missing TickerMetadata for an open position - our own message.
        raise AppError(500, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        # Not surfaced: unexpected errors can embed connection details.
        logger.exception("Unexpected error computing portfolio dividends")
        raise AppError(500, "Internal server error") from exc
