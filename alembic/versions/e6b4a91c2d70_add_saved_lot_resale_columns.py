"""add resale columns to saved_lots

Revision ID: e6b4a91c2d70
Revises: d5e7c2a84b19
Create Date: 2026-11-27 14:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e6b4a91c2d70"
down_revision: Union[str, Sequence[str], None] = "d5e7c2a84b19"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "saved_lots",
        sa.Column(
            "purchased_for_resale",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column("saved_lots", sa.Column("resale_price", sa.Integer(), nullable=True))
    op.add_column(
        "saved_lots", sa.Column("resale_description", sa.Text(), nullable=True)
    )
    op.create_index(
        "ix_saved_lots_purchased_for_resale",
        "saved_lots",
        ["purchased_for_resale"],
        postgresql_where=sa.text("purchased_for_resale IS TRUE"),
        sqlite_where=sa.text("purchased_for_resale = 1"),
    )


def downgrade() -> None:
    op.drop_index("ix_saved_lots_purchased_for_resale", table_name="saved_lots")
    op.drop_column("saved_lots", "resale_description")
    op.drop_column("saved_lots", "resale_price")
    op.drop_column("saved_lots", "purchased_for_resale")
