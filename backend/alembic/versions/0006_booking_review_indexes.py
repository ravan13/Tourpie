"""add missing foreign-key indexes on users, bookings and reviews

Revision 0004 reconciled the index inventory defined by ``app.models`` at that
time, but five foreign-key columns were never covered by any index:

  * ``users.agency_id``
  * ``bookings.user_id``
  * ``bookings.package_id``
  * ``reviews.user_id``
  * ``reviews.package_id``

Those columns back hot read paths (agency staff listing, "my bookings",
per-package review aggregation and the joins between bookings/reviews and
users/packages), where an unindexed column forces a sequential scan. This
revision adds one plain, non-unique, single-column btree index per column.

The list below is frozen and literal. This revision never imports the
application models, so later model edits can never change what it does. DDL is
ordinary transactional PostgreSQL, matching revision 0004: ``CREATE INDEX
CONCURRENTLY`` is deliberately not used, so the whole revision either applies
or rolls back. Revision 0004's manifest is left untouched.

Downgrade drops exactly the five indexes this revision created, by name.

Revision ID: 0006_booking_review_indexes
Revises: 0005_package_null_backfills
Create Date: 2026-11-29

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006_booking_review_indexes"
down_revision: Union[str, None] = "0005_package_null_backfills"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Frozen manifest: (table, index_name, column). Every entry is a non-unique,
# single-column btree index created only when this revision runs.
INDEXES = (
    ("users", "ix_users_agency_id", "agency_id"),
    ("bookings", "ix_bookings_user_id", "user_id"),
    ("bookings", "ix_bookings_package_id", "package_id"),
    ("reviews", "ix_reviews_user_id", "user_id"),
    ("reviews", "ix_reviews_package_id", "package_id"),
)

INDEX_NAMES = frozenset(name for _table, name, _column in INDEXES)


def upgrade() -> None:
    for table, name, column in INDEXES:
        op.create_index(name, table, [column], unique=False)


def downgrade() -> None:
    for table, name, _column in INDEXES:
        op.drop_index(name, table_name=table)
