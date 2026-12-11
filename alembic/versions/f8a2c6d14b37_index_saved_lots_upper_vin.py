"""index saved_lots upper(vin)

Revision ID: f8a2c6d14b37
Revises: e6b4a91c2d70
Create Date: 2026-12-11 14:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f8a2c6d14b37"
down_revision: Union[str, Sequence[str], None] = "e6b4a91c2d70"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "ix_saved_lots_vin_upper"


def upgrade() -> None:
    # CONCURRENTLY cannot run inside a transaction. The catalog is about 3 GB,
    # so a blocking create would stall lot writes for the whole build.
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.create_index(
                _INDEX,
                "saved_lots",
                [sa.text("upper(vin)")],
                unique=False,
                postgresql_concurrently=True,
            )
        return
    op.create_index(
        _INDEX,
        "saved_lots",
        [sa.text("upper(vin)")],
        unique=False,
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.drop_index(
                _INDEX,
                table_name="saved_lots",
                postgresql_concurrently=True,
            )
        return
    op.drop_index(_INDEX, table_name="saved_lots")
