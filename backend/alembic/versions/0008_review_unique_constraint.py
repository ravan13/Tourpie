"""add unique index ``uq_reviews_user_package`` on reviews(user_id, package_id)

``create_review`` performs an application-level upsert (find an existing review
for ``(user_id, package_id)`` and update it, otherwise insert). Nothing in the
database enforced that key, so two concurrent requests could each read "no
existing review" and both insert, leaving duplicate reviews for the same user
and package. The per-package review listing, the Top-Rated aggregation and the
agency review listing would then double-count and the "one review per user per
package" rule would be silently broken.

This revision adds the single missing guarantee: a named unique index,
``uq_reviews_user_package``, over ``reviews(user_id, package_id)``. The model
metadata (``app.models.Review.__table_args__``) declares the same index, so an
ORM-built schema and an Alembic-built schema agree. It is created as a unique
*index* (matching the model and the ``uq_*`` indexes owned by revision 0003),
not a table constraint.

Duplicate safety
  Before any DDL runs, the migration counts duplicate key groups with a
  read-only ``GROUP BY ... HAVING COUNT(*) > 1`` query. If any group exists the
  revision aborts with a clear ``DuplicateReviewError`` and creates nothing.
  Existing reviews are never deleted, merged or modified: resolving the
  duplicates is a deliberate manual decision.

  NULL keys are excluded from the check because PostgreSQL treats NULLs as
  distinct in a unique index (multiple rows with a NULL ``user_id`` or a NULL
  ``package_id`` are permitted), so only genuinely conflicting non-NULL pairs
  can block the index.

The pre-check is plain SQL executed through the migration's bind, so the same
code path runs on PostgreSQL (production) and SQLite (tests). It is a read-only
statement and runs inside the migration's transaction.

Downgrade drops exactly the one index this revision created, by name.

Revision ID: 0008_review_unique_constraint
Revises: 0007_normalize_agency_status
Create Date: 2026-12-22

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008_review_unique_constraint"
down_revision: Union[str, None] = "0007_normalize_agency_status"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


INDEX_NAME = "uq_reviews_user_package"
TABLE_NAME = "reviews"
COLUMNS = ("user_id", "package_id")


class DuplicateReviewError(RuntimeError):
    """Raised when duplicate ``(user_id, package_id)`` rows block the index."""


# Read-only duplicate pre-check. NULL keys are excluded: they are not conflicts
# for a unique index. Only a count is read; no row values are selected.
_DUPLICATE_GROUPS_SQL = sa.text(
    "SELECT COUNT(*) FROM ("
    "SELECT 1 FROM " + TABLE_NAME + " "
    "WHERE user_id IS NOT NULL AND package_id IS NOT NULL "
    "GROUP BY user_id, package_id HAVING COUNT(*) > 1"
    ") AS duplicate_groups"
)


def _count_duplicate_groups(bind) -> int:
    return int(bind.execute(_DUPLICATE_GROUPS_SQL).scalar() or 0)


def _assert_no_duplicates(bind) -> None:
    offenders = _count_duplicate_groups(bind)
    if offenders:
        raise DuplicateReviewError(
            "Cannot create unique index %s: %d duplicate group(s) on %s(%s). "
            "Resolve the duplicate reviews manually before rerunning this "
            "migration; this revision never deletes or modifies reviews."
            % (INDEX_NAME, offenders, TABLE_NAME, ", ".join(COLUMNS))
        )


def upgrade() -> None:
    bind = op.get_bind()
    if bind is None:
        raise RuntimeError(
            "0008_review_unique_constraint needs a live connection for its "
            "duplicate pre-check; it cannot be rendered with 'alembic upgrade --sql'."
        )
    _assert_no_duplicates(bind)
    op.create_index(INDEX_NAME, TABLE_NAME, list(COLUMNS), unique=True)


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
