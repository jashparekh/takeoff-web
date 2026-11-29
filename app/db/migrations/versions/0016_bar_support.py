"""bars.support: an extra top bar over an interior ('conti') or end ('end') support, as tabular schedules give it

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-29 15:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0016'
down_revision: Union[str, Sequence[str], None] = '0015'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('bars', sa.Column('support', sa.String(length=8), nullable=True))
    op.create_check_constraint('support_valid', 'bars', "support IS NULL OR support IN ('conti', 'end')")


def downgrade() -> None:
    op.drop_constraint('support_valid', 'bars', type_='check')
    op.drop_column('bars', 'support')
