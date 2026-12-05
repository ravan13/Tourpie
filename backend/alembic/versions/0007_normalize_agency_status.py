"""normalize legacy agencies.status values to the canonical vocabulary

The authorization audit (finding C1) found ``agencies.status`` written and read
with two incompatible vocabularies. Historical rows may still carry the legacy
values ``inactive`` (no decision recorded) and ``approved`` (a synonym for
``active``). Step 1 introduced the canonical vocabulary in
``app.models.AgencyStatus``: ``pending`` / ``active`` / ``rejected`` /
``suspended`` / ``deleted``. This revision rewrites the stored data so every row
uses it.

Only ``agencies.status`` *data* is touched. The column stays a plain ``String``;
its type, nullability, any index, any constraint and any foreign key are left
exactly as they are, so no schema redesign (and no database Enum / CHECK) is
introduced.

Upgrade mapping
  * ``inactive``  -> resolved from the agency's *latest* ``agency_applications``
    decision: ``approved`` -> ``active``; ``rejected`` -> ``rejected``;
    ``pending`` / ``pending_verification`` -> ``pending``; no application ->
    ``pending``.
  * ``approved``  -> ``active``
  * ``active``    -> ``active``
  * ``pending``   -> ``pending``
  * ``rejected``  -> ``rejected``
  * ``suspended`` -> ``suspended``
  * ``deleted``   -> ``deleted``
  * NULL, empty, whitespace-only or any other unexpected value -> ``pending``.

Fallback behavior (documented, deliberate)
  Any value this revision cannot classify is mapped to ``pending``. An ambiguous
  value is never silently promoted to ``active``: ``active`` grants access, so
  the conservative fallback is the one that fails closed. Comparisons trim and
  lower-case the stored value first, so ``'Active'`` and ``' PENDING '`` are
  recognized rather than treated as unknown.

How the latest application is determined
  The latest application is the row with the greatest ``submitted_at``. Ties are
  broken by the greatest ``id`` (a strictly increasing, deterministic value), so
  the result never depends on physical row order. ``submitted_at`` NULLs are
  treated as the oldest and sorted last; that ordering is expressed portably
  (``ORDER BY (submitted_at IS NULL), submitted_at DESC, id DESC``) so the query
  behaves identically on SQLite and PostgreSQL. Application rows are only read,
  never written: application history is preserved verbatim.

Idempotence
  The two statements are written so a second run changes nothing: no ``inactive``
  row survives the first run, and the second statement only selects rows whose
  value is not already one of the five canonical strings.

Downgrade (lossy, no reliable inverse)
  The mapping cannot be inverted. ``active`` may have come from ``active``,
  ``approved`` or ``inactive`` with an approved application; ``pending`` may have
  come from ``pending``, a still-pending application, a missing application or an
  unexpected value; the same ambiguity applies to ``rejected``. Reconstructing
  the original value would require inventing history, so the downgrade is a
  deliberate no-op: it never rewrites data. The canonical values written by the
  upgrade are kept.

Revision ID: 0007_normalize_agency_status
Revises: 0006_booking_review_indexes
Create Date: 2026-11-29

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007_normalize_agency_status"
down_revision: Union[str, None] = "0006_booking_review_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# The canonical vocabulary introduced by ``app.models.AgencyStatus``. Frozen as
# a literal so this revision never imports application code, and so later model
# edits cannot change what it does.
CANONICAL_STATUSES = ("pending", "active", "rejected", "suspended", "deleted")

LEGACY_INACTIVE = "inactive"

# Conservative fallback for anything this revision cannot classify.
FALLBACK_STATUS = "pending"

# Direct legacy -> canonical mapping for values that are unambiguous on their
# own (matched case-insensitively after trimming).
DIRECT_STATUS_MAP = (
    ("approved", "active"),
    ("active", "active"),
    ("pending", "pending"),
    ("rejected", "rejected"),
    ("suspended", "suspended"),
    ("deleted", "deleted"),
)

# Latest application decision -> canonical agency status, used only for legacy
# ``inactive`` rows. Both the enum *name* (``PENDING`` etc., which is what the
# SQLAlchemy Enum column stores) and the enum *value* (``pending_verification``)
# are covered, because the comparison lower-cases the stored text first.
APPLICATION_DECISION_MAP = (
    ("approved", "active"),
    ("rejected", "rejected"),
    ("pending", "pending"),
    ("pending_verification", "pending"),
)


def _case_from(pairs) -> str:
    """Render an ``IF/THEN`` chain for a ``CASE <expr> WHEN ... END`` block."""
    return " ".join("WHEN '%s' THEN '%s'" % (key, value) for key, value in pairs)


# Latest application status for the agency in the enclosing UPDATE, or NULL when
# the agency has no application. ``CAST(... AS TEXT)`` keeps ``LOWER`` valid even
# where ``agency_applications.status`` is a native PostgreSQL enum type.
_LATEST_APPLICATION_STATUS_SQL = (
    "SELECT LOWER(TRIM(CAST(aa.status AS TEXT))) "
    "FROM agency_applications AS aa "
    "WHERE aa.agency_id = agencies.id "
    "ORDER BY (aa.submitted_at IS NULL), aa.submitted_at DESC, aa.id DESC "
    "LIMIT 1"
)

_CANONICAL_IN_LIST_SQL = ", ".join("'%s'" % value for value in CANONICAL_STATUSES)

# 1) Resolve legacy ``inactive`` rows from the latest application decision.
_RESOLVE_INACTIVE_SQL = sa.text(
    "UPDATE agencies SET status = CASE (" + _LATEST_APPLICATION_STATUS_SQL + ") "
    + _case_from(APPLICATION_DECISION_MAP)
    + " ELSE '" + FALLBACK_STATUS + "' END "
    "WHERE LOWER(TRIM(status)) = '" + LEGACY_INACTIVE + "'"
)

# 2) Map every other value to the canonical vocabulary. NULL, empty and any
#    unrecognized value fall through to the conservative fallback.
_NORMALIZE_REMAINING_SQL = sa.text(
    "UPDATE agencies SET status = CASE LOWER(TRIM(status)) "
    + _case_from(DIRECT_STATUS_MAP)
    + " ELSE '" + FALLBACK_STATUS + "' END "
    "WHERE status IS NULL OR status NOT IN (" + _CANONICAL_IN_LIST_SQL + ")"
)


def upgrade() -> None:
    # Order matters: 'inactive' must be resolved from application history before
    # the generic normalization pass runs (that pass has no 'inactive' branch and
    # would otherwise send those rows to the fallback).
    op.execute(_RESOLVE_INACTIVE_SQL)
    op.execute(_NORMALIZE_REMAINING_SQL)


def downgrade() -> None:
    # Deliberate no-op: the mapping is lossy and has no reliable inverse (see the
    # module docstring). Reversing it would mean inventing historical values, so
    # nothing is rewritten here.
    pass
