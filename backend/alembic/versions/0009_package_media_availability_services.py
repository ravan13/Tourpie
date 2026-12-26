"""package availability table and structured included/excluded services

Adds the database foundation for the Sprint 3.3 package media / availability /
included-services work. Application behavior is not changed by this revision; it
only creates schema objects that the models already describe.

Upgrade:
  * ``packages.included_services`` (TEXT NULL) - structured list, JSON-encoded,
    mirroring the existing ``packages.highlights`` column.
  * ``packages.excluded_services`` (TEXT NULL) - same shape.
  * ``package_availability`` - one row per blocked date or capacity override for
    a single package. Columns: ``id``, ``package_id`` (FK -> ``packages.id``),
    ``date``, ``is_blocked`` (default false), ``capacity_override`` (NULL), and
    ``created_at`` / ``updated_at`` timestamps. It mirrors the existing
    ``agency_availability`` table, but is package-scoped rather than agency-scoped.
  * Indexes:
      - ``uq_package_availability_package_date`` unique on ``(package_id, date)``
        so a package has at most one entry per day;
      - ``ix_package_availability_package_id`` and ``ix_package_availability_date``
        lookup indexes for per-package and date-range scans.

Both objects are purely additive. The new columns are nullable and no existing
row is read or written, so a database with data upgrades without a back-fill.

Downgrade removes exactly the objects this revision created and nothing else: the
two indexes, the ``package_availability`` table, and the two ``packages`` columns.
The column drops use Alembic batch mode on SQLite (which has no ``DROP COLUMN``
on older engines) and a plain ``ALTER TABLE`` on PostgreSQL.

Revision ID: 0009_package_media_availability_services
Revises: 0008_review_unique_constraint
Create Date: 2026-12-24

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009_package_media_availability_services"
down_revision: Union[str, None] = "0008_review_unique_constraint"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


AVAILABILITY_TABLE = "package_availability"
PACKAGE_SERVICE_COLUMNS = ("included_services", "excluded_services")
UNIQUE_INDEX_NAME = "uq_package_availability_package_date"
LOOKUP_INDEXES = (
    ("ix_package_availability_package_id", "package_id"),
    ("ix_package_availability_date", "date"),
)


def _drop_package_column(column: str) -> None:
    """Drop ``packages.<column>`` for the active dialect.

    SQLite (before 3.35) has no ``DROP COLUMN``, so Alembic batch mode recreates
    the table from its live definition and copies the rows. PostgreSQL supports a
    plain ``ALTER TABLE ... DROP COLUMN``.
    """
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table("packages") as batch_op:
            batch_op.drop_column(column)
    else:
        op.drop_column("packages", column)


def upgrade() -> None:
    # Structured service lists on packages (nullable, JSON-encoded text).
    for column in PACKAGE_SERVICE_COLUMNS:
        op.add_column("packages", sa.Column(column, sa.Text(), nullable=True))

    op.create_table(
        AVAILABILITY_TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("package_id", sa.Integer(), sa.ForeignKey("packages.id"), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("is_blocked", sa.Boolean(), nullable=True),
        sa.Column("capacity_override", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )

    op.create_index(
        UNIQUE_INDEX_NAME,
        AVAILABILITY_TABLE,
        ["package_id", "date"],
        unique=True,
    )
    for index_name, column in LOOKUP_INDEXES:
        op.create_index(index_name, AVAILABILITY_TABLE, [column], unique=False)


def downgrade() -> None:
    # Drop the indexes explicitly (in reverse creation order) before the table so
    # the removal is by-name and does not depend on implicit cascade behavior.
    for index_name, _column in reversed(LOOKUP_INDEXES):
        op.drop_index(index_name, table_name=AVAILABILITY_TABLE)
    op.drop_index(UNIQUE_INDEX_NAME, table_name=AVAILABILITY_TABLE)

    op.drop_table(AVAILABILITY_TABLE)

    for column in reversed(PACKAGE_SERVICE_COLUMNS):
        _drop_package_column(column)
