"""add hidden_vins table

Revision ID: a1c3e5b79d04
Revises: f8a2c6d14b37
Create Date: 2026-12-14 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1c3e5b79d04"
down_revision: Union[str, Sequence[str], None] = "f8a2c6d14b37"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "hidden_vins",
        sa.Column("vin", sa.String(length=20), primary_key=True),
        sa.Column(
            "hidden_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("hidden_by", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("hidden_vins")
