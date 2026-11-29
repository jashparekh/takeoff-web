"""members.kind 'stair': a staircase read off its detail sheet (flights, landings, waist, bars in `data`)

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-29 18:00:00

"""
from typing import Sequence, Union

from alembic import op


revision: str = '0017'
down_revision: Union[str, Sequence[str], None] = '0016'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint('kind_valid', 'members', type_='check')
    op.create_check_constraint('kind_valid', 'members', "kind IN ('beam', 'column', 'slab_panel', 'panel', 'stair')")


def downgrade() -> None:
    op.drop_constraint('kind_valid', 'members', type_='check')
    op.create_check_constraint('kind_valid', 'members', "kind IN ('beam', 'column', 'slab_panel', 'panel')")
