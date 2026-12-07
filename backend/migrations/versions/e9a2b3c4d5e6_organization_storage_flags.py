"""Add organization storage flags for snapshots and avatars.

Revision ID: e9a2b3c4d5e6
Revises: d8f3a5b12c01
Create Date: 2026-11-20
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = 'e9a2b3c4d5e6'
down_revision: Union[str, None] = 'd8f3a5b12c01'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('organizations', schema=None) as batch_op:
        batch_op.add_column(sa.Column('store_scan_snapshots', sa.Boolean(), server_default=sa.text('0'), nullable=False))
        batch_op.add_column(sa.Column('store_enrollment_avatar', sa.Boolean(), server_default=sa.text('0'), nullable=False))


def downgrade() -> None:
    with op.batch_alter_table('organizations', schema=None) as batch_op:
        batch_op.drop_column('store_enrollment_avatar')
        batch_op.drop_column('store_scan_snapshots')
