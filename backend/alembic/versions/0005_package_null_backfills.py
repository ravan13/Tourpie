"""backfill and enforce NOT NULL on packages lifecycle columns

Moves the three NULL back-fills that used to run inside the request path
(``app.routers.packages._apply_lifecycle_updates``) into a one-time migration
and then pins the columns to NOT NULL so they can never be NULL again.

Upgrade:
  * ``packages.status``        NULL -> 'active'
  * ``packages.created_at``    NULL -> current UTC timestamp
  * ``packages.updated_at``    NULL -> current UTC timestamp
  * only after the back-fill completes, ``status``, ``created_at`` and
    ``updated_at`` are tightened to NOT NULL.

The back-fill only touches rows whose target column is NULL, so every existing
non-NULL value is preserved. The timestamp is supplied as a bound Python
``datetime`` (UTC) rather than dialect-specific SQL, so the same statement runs
verbatim on SQLite and PostgreSQL.

The NOT NULL change is dialect-aware: PostgreSQL uses a plain ``ALTER COLUMN``,
while SQLite (which has no ALTER COLUMN) uses Alembic batch mode, which recreates
the table from the live definition and preserves its rows. No index or constraint
owned by another revision is dropped or recreated, and ``start_date`` /
``end_date`` are left untouched.

Downgrade restores the three columns to nullable. It removes no data and changes
no stored value.

Revision ID: 0005_package_null_backfills
Revises: 0004_reconcile_model_indexes
Create Date: 2026-11-29

"""
import datetime
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005_package_null_backfills"
down_revision: Union[str, None] = "0004_reconcile_model_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# (column, existing_type) for the three columns this revision pins. Order is the
# order the NOT NULL change is applied; it does not affect the back-fill.
_NOT_NULL_COLUMNS = (
    ("status", sa.String()),
    ("created_at", sa.DateTime()),
    ("updated_at", sa.DateTime()),
)


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _set_nullable(column: str, existing_type, nullable: bool) -> None:
    """Toggle NOT NULL on ``packages.<column>`` for the active dialect.

    PostgreSQL supports ``ALTER COLUMN`` directly. SQLite does not, so batch
    mode is used there; Alembic recreates the table from its live definition and
    copies the rows, leaving the data intact.
    """
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table("packages") as batch_op:
            batch_op.alter_column(column, existing_type=existing_type, nullable=nullable)
    else:
        op.alter_column("packages", column, existing_type=existing_type, nullable=nullable)


def upgrade() -> None:
    now = _utcnow()

    # Back-fill first: only NULL rows are written, so present values survive.
    op.execute(
        sa.text("UPDATE packages SET status = :value WHERE status IS NULL").bindparams(
            value="active"
        )
    )
    op.execute(
        sa.text("UPDATE packages SET created_at = :now WHERE created_at IS NULL").bindparams(
            now=now
        )
    )
    op.execute(
        sa.text("UPDATE packages SET updated_at = :now WHERE updated_at IS NULL").bindparams(
            now=now
        )
    )

    # Tighten only after the back-fill, so the constraint cannot fail on data
    # this revision was meant to repair.
    for column, existing_type in _NOT_NULL_COLUMNS:
        _set_nullable(column, existing_type, nullable=False)


def downgrade() -> None:
    # Restore nullable columns. No row is deleted and no value is rewritten.
    for column, existing_type in _NOT_NULL_COLUMNS:
        _set_nullable(column, existing_type, nullable=True)
