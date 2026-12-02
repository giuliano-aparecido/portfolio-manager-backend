"""multi-currency passive investments

Revision ID: c3e9f1a5d7b2
Revises: b2d8e0f1c3a4
Create Date: 2026-12-02 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c3e9f1a5d7b2'
down_revision: Union[str, Sequence[str], None] = 'b2d8e0f1c3a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    for table in ('passive_transactions', 'passive_recurring_deposits'):
        _add_currency_column_backfilled_from_investment(table)
    _create_gain_loss_table()
    _move_gain_loss_into_new_table()
    op.drop_column('passive_investments', 'gain_loss_updated_at')
    op.drop_column('passive_investments', 'gain_loss_pct')


def _add_currency_column_backfilled_from_investment(table: str) -> None:
    op.add_column(table, sa.Column('currency', sa.String(), nullable=True))
    op.execute(
        f"UPDATE {table} SET currency = passive_investments.currency "
        f"FROM passive_investments WHERE {table}.passive_investment_id = passive_investments.id"
    )
    op.alter_column(table, 'currency', nullable=False)


def _create_gain_loss_table() -> None:
    op.create_table('passive_currency_gain_loss',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('passive_investment_id', sa.Integer(), nullable=False),
    sa.Column('currency', sa.String(), nullable=False),
    sa.Column('gain_loss_pct', sa.Float(), nullable=True),
    sa.Column('gain_loss_updated_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['passive_investment_id'], ['passive_investments.id'], name='fk_passive_currency_gain_loss_investment', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_passive_currency_gain_loss')),
    sa.UniqueConstraint('passive_investment_id', 'currency', name=op.f('uq_passive_currency_gain_loss_passive_investment_id'))
    )


def _move_gain_loss_into_new_table() -> None:
    op.execute(
        "INSERT INTO passive_currency_gain_loss (passive_investment_id, currency, gain_loss_pct, gain_loss_updated_at) "
        "SELECT id, currency, gain_loss_pct, gain_loss_updated_at FROM passive_investments "
        "WHERE gain_loss_pct IS NOT NULL"
    )


def _count_rows(query: str) -> int:
    return op.get_bind().execute(sa.text(query)).scalar_one()


def _refuse_downgrade_that_would_lose_data() -> None:
    rows_in_other_currency = _count_rows(
        "SELECT (SELECT COUNT(*) FROM passive_transactions t "
        "JOIN passive_investments i ON i.id = t.passive_investment_id WHERE t.currency <> i.currency) "
        "+ (SELECT COUNT(*) FROM passive_recurring_deposits r "
        "JOIN passive_investments i ON i.id = r.passive_investment_id WHERE r.currency <> i.currency)"
    )
    gain_loss_in_other_currency = _count_rows(
        "SELECT COUNT(*) FROM passive_currency_gain_loss g "
        "JOIN passive_investments i ON i.id = g.passive_investment_id "
        "WHERE g.currency <> i.currency AND g.gain_loss_pct IS NOT NULL"
    )
    if rows_in_other_currency or gain_loss_in_other_currency:
        raise RuntimeError(
            "Refusing to downgrade: it would lose data. "
            f"{rows_in_other_currency} transaction/recurring-deposit rows are in a currency other than their "
            f"investment's currency (they would be misread in it), and {gain_loss_in_other_currency} "
            "gain/loss percentages are for other currencies (they would be discarded). "
            "Make every investment single-currency first."
        )


def downgrade() -> None:
    """Downgrade schema.

    Only possible for single-currency data; see _refuse_downgrade_that_would_lose_data.
    """
    _refuse_downgrade_that_would_lose_data()
    _restore_gain_loss_columns_on_investments()
    op.drop_table('passive_currency_gain_loss')
    op.drop_column('passive_recurring_deposits', 'currency')
    op.drop_column('passive_transactions', 'currency')


def _restore_gain_loss_columns_on_investments() -> None:
    op.add_column('passive_investments', sa.Column('gain_loss_pct', sa.Float(), nullable=True))
    op.add_column('passive_investments', sa.Column('gain_loss_updated_at', sa.DateTime(timezone=True), nullable=True))
    op.execute(
        "UPDATE passive_investments SET gain_loss_pct = g.gain_loss_pct, gain_loss_updated_at = g.gain_loss_updated_at "
        "FROM passive_currency_gain_loss g "
        "WHERE g.passive_investment_id = passive_investments.id AND g.currency = passive_investments.currency"
    )
