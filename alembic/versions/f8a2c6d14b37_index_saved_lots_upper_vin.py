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
# Serializes the HTTP, gRPC, and scheduler processes, which all run migrations.
_LOCK_KEY = 82420011


def upgrade() -> None:
    # CONCURRENTLY cannot run inside a transaction. The catalog is about 3 GB,
    # so a blocking create would stall lot writes for the whole build.
    if op.get_bind().dialect.name != "postgresql":
        op.create_index(
            _INDEX,
            "saved_lots",
            [sa.text("upper(vin)")],
            unique=False,
            if_not_exists=True,
        )
        return

    with op.get_context().autocommit_block():
        connection = op.get_bind()
        connection.execute(sa.text("SELECT pg_advisory_lock(:key)"), {"key": _LOCK_KEY})
        try:
            # A killed CONCURRENTLY build leaves an invalid index behind, and
            # the next CREATE then fails with "already exists".
            invalid = connection.execute(
                sa.text(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM pg_index AS i
                        JOIN pg_class AS c ON c.oid = i.indexrelid
                        WHERE c.relname = :name
                          AND NOT i.indisvalid
                    )
                    """
                ),
                {"name": _INDEX},
            ).scalar()
            if invalid:
                connection.execute(
                    sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
                )
            connection.execute(
                sa.text(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} "
                    "ON saved_lots (upper(vin))"
                )
            )
        finally:
            connection.execute(
                sa.text("SELECT pg_advisory_unlock(:key)"), {"key": _LOCK_KEY}
            )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        op.drop_index(_INDEX, table_name="saved_lots", if_exists=True)
        return

    with op.get_context().autocommit_block():
        connection = op.get_bind()
        connection.execute(sa.text("SELECT pg_advisory_lock(:key)"), {"key": _LOCK_KEY})
        try:
            connection.execute(
                sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
            )
        finally:
            connection.execute(
                sa.text("SELECT pg_advisory_unlock(:key)"), {"key": _LOCK_KEY}
            )
