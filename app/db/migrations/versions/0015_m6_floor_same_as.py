"""m6 typical floors: a floor without drawings can be the same as a measured floor

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-29 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0015'
down_revision: Union[str, Sequence[str], None] = '0014'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('floors', sa.Column('same_as_id', sa.Uuid(), nullable=True))
    op.create_foreign_key('fk_floors_same_as', 'floors', 'floors', ['same_as_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    op.drop_constraint('fk_floors_same_as', 'floors', type_='foreignkey')
    op.drop_column('floors', 'same_as_id')
