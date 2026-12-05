"""SQLite tests for alembic revision ``0007_normalize_agency_status``.

The revision is loaded directly from its file (its module name starts with a
digit, so it cannot be imported normally). ``upgrade()`` / ``downgrade()`` are
driven against an isolated in-memory SQLite database whose ``agencies`` and
``agency_applications`` tables are created in their pre-migration shape. No
production or external database is contacted, and no PostgreSQL connection is
used.

PostgreSQL compatibility of this revision is *not* exercised here: the project
ships no PostgreSQL test/rehearsal harness. The statements only use constructs
that are portable across SQLite and PostgreSQL (``LOWER`` / ``TRIM`` / ``CAST``,
a correlated scalar subquery, ``CASE``, ``LIMIT 1``, and boolean sort keys).

Run with:
    backend/.venv/Scripts/python.exe tests/test_alembic_0007_normalize_agency_status.py
"""

import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from alembic.migration import MigrationContext  # noqa: E402
from alembic.operations import Operations  # noqa: E402

REVISION_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "0007_normalize_agency_status.py"
)

_spec = importlib.util.spec_from_file_location("rev_0007_normalize_agency_status", REVISION_PATH)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


# Minimal pre-migration schema: the two tables this revision touches. Only the
# columns the revision reads (plus a ``reviewed_at`` decoy it must *not* use) are
# declared; ``agencies.status`` is a plain nullable VARCHAR, exactly as the model
# declares it.
_PRE_MIGRATION_DDL = (
    """
    CREATE TABLE agencies (
        id INTEGER PRIMARY KEY,
        name VARCHAR NOT NULL,
        status VARCHAR
    )
    """,
    """
    CREATE TABLE agency_applications (
        id INTEGER PRIMARY KEY,
        agency_id INTEGER REFERENCES agencies(id),
        status VARCHAR,
        submitted_at DATETIME,
        reviewed_at DATETIME
    )
    """,
)


class MigrationBase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        with self.engine.begin() as conn:
            for statement in _PRE_MIGRATION_DDL:
                conn.exec_driver_sql(statement)

        self.conn = self.engine.connect()
        self.ops = Operations(MigrationContext.configure(self.conn))
        self._real_op = mig.op
        mig.op = self.ops

    def tearDown(self):
        mig.op = self._real_op
        self.conn.close()
        self.engine.dispose()

    # --- helpers ---------------------------------------------------------
    def insert_agency(self, agency_id, status):
        self.conn.exec_driver_sql(
            "INSERT INTO agencies (id, name, status) VALUES (?, ?, ?)",
            (agency_id, "agency-%s" % agency_id, status),
        )

    def insert_application(self, app_id, agency_id, status, submitted_at, reviewed_at=None):
        self.conn.exec_driver_sql(
            "INSERT INTO agency_applications "
            "(id, agency_id, status, submitted_at, reviewed_at) VALUES (?, ?, ?, ?, ?)",
            (app_id, agency_id, status, submitted_at, reviewed_at),
        )

    def agency_status(self, agency_id):
        row = self.conn.exec_driver_sql(
            "SELECT status FROM agencies WHERE id = ?", (agency_id,)
        ).fetchone()
        return None if row is None else row[0]

    def application_rows(self):
        return self.conn.exec_driver_sql(
            "SELECT id, agency_id, status, submitted_at FROM agency_applications ORDER BY id"
        ).fetchall()

    def statuses(self):
        return {
            row[0]: row[1]
            for row in self.conn.exec_driver_sql("SELECT id, status FROM agencies ORDER BY id")
        }


class RevisionWiringTests(unittest.TestCase):
    def test_revision_id(self):
        self.assertEqual(mig.revision, "0007_normalize_agency_status")

    def test_parent_revision_is_0006(self):
        self.assertEqual(mig.down_revision, "0006_booking_review_indexes")

    def test_canonical_statuses_are_frozen(self):
        self.assertCountEqual(
            mig.CANONICAL_STATUSES,
            ("pending", "active", "rejected", "suspended", "deleted"),
        )

    def test_direct_status_map_contract(self):
        self.assertCountEqual(
            mig.DIRECT_STATUS_MAP,
            (
                ("approved", "active"),
                ("active", "active"),
                ("pending", "pending"),
                ("rejected", "rejected"),
                ("suspended", "suspended"),
                ("deleted", "deleted"),
            ),
        )

    def test_application_decision_map_contract(self):
        self.assertCountEqual(
            mig.APPLICATION_DECISION_MAP,
            (
                ("approved", "active"),
                ("rejected", "rejected"),
                ("pending", "pending"),
                ("pending_verification", "pending"),
            ),
        )

    def test_fallback_is_pending_not_active(self):
        self.assertEqual(mig.FALLBACK_STATUS, "pending")

    def test_revision_does_not_import_application_models(self):
        for line in REVISION_PATH.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            self.assertFalse(stripped.startswith("from app"))
            self.assertFalse(stripped.startswith("import app"))


class InactiveResolutionTests(MigrationBase):
    """Legacy ``inactive`` rows resolved from the latest application decision."""

    def test_inactive_with_latest_approved_application_becomes_active(self):
        self.insert_agency(1, "inactive")
        self.insert_application(1, 1, "APPROVED", "2026-01-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "active")

    def test_inactive_with_latest_rejected_application_becomes_rejected(self):
        self.insert_agency(1, "inactive")
        self.insert_application(1, 1, "REJECTED", "2026-01-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "rejected")

    def test_inactive_with_latest_pending_application_becomes_pending(self):
        self.insert_agency(1, "inactive")
        self.insert_application(1, 1, "PENDING", "2026-01-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "pending")

    def test_inactive_with_pending_verification_value_becomes_pending(self):
        # Also accept the enum *value* spelling, in case a row stores it.
        self.insert_agency(1, "inactive")
        self.insert_application(1, 1, "pending_verification", "2026-01-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "pending")

    def test_inactive_with_no_application_becomes_pending(self):
        self.insert_agency(1, "inactive")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "pending")

    def test_inactive_uses_the_latest_application_by_submitted_at(self):
        self.insert_agency(1, "inactive")
        self.insert_application(1, 1, "REJECTED", "2026-01-01 00:00:00")
        self.insert_application(2, 1, "APPROVED", "2026-02-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "active")

    def test_reviewed_at_does_not_change_latest_selection(self):
        # The older submission was reviewed *later*; ``submitted_at`` still wins,
        # so the newer (approved) application decides the outcome.
        self.insert_agency(1, "inactive")
        self.insert_application(
            1, 1, "REJECTED", "2026-01-01 00:00:00", reviewed_at="2026-03-01 00:00:00"
        )
        self.insert_application(
            2, 1, "APPROVED", "2026-02-01 00:00:00", reviewed_at="2026-02-05 00:00:00"
        )
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "active")

    def test_submitted_at_tie_is_broken_by_highest_id(self):
        self.insert_agency(1, "inactive")
        same = "2026-01-01 00:00:00"
        self.insert_application(10, 1, "APPROVED", same)
        self.insert_application(11, 1, "REJECTED", same)
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "rejected")

    def test_null_submitted_at_is_treated_as_oldest(self):
        self.insert_agency(1, "inactive")
        self.insert_application(1, 1, "APPROVED", None)
        self.insert_application(2, 1, "REJECTED", "2026-01-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "rejected")

    def test_applications_of_other_agencies_are_ignored(self):
        self.insert_agency(1, "inactive")
        self.insert_agency(2, "active")
        self.insert_application(1, 2, "APPROVED", "2026-01-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "pending")
        self.assertEqual(self.agency_status(2), "active")

    def test_inactive_latest_application_with_unexpected_status_falls_back(self):
        self.insert_agency(1, "inactive")
        self.insert_application(1, 1, "archived", "2026-01-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "pending")


class DirectMappingTests(MigrationBase):
    def test_existing_canonical_values_are_unchanged(self):
        for index, status in enumerate(
            ("active", "pending", "rejected", "suspended", "deleted"), start=1
        ):
            self.insert_agency(index, status)
        mig.upgrade()
        self.assertEqual(
            self.statuses(),
            {
                1: "active",
                2: "pending",
                3: "rejected",
                4: "suspended",
                5: "deleted",
            },
        )

    def test_legacy_approved_becomes_active(self):
        self.insert_agency(1, "approved")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "active")

    def test_legacy_approved_ignores_application_history(self):
        self.insert_agency(1, "approved")
        self.insert_application(1, 1, "REJECTED", "2026-01-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "active")

    def test_mixed_case_and_whitespace_are_normalized(self):
        self.insert_agency(1, "Active")
        self.insert_agency(2, "  pending ")
        self.insert_agency(3, "SUSPENDED")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "active")
        self.assertEqual(self.agency_status(2), "pending")
        self.assertEqual(self.agency_status(3), "suspended")

    def test_mixed_case_inactive_is_still_resolved(self):
        self.insert_agency(1, "INACTIVE")
        self.insert_application(1, 1, "APPROVED", "2026-01-01 00:00:00")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "active")


class EdgeValueTests(MigrationBase):
    def test_null_status_becomes_pending(self):
        self.insert_agency(1, None)
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "pending")

    def test_empty_status_becomes_pending(self):
        self.insert_agency(1, "")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "pending")

    def test_whitespace_only_status_becomes_pending(self):
        self.insert_agency(1, "   ")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "pending")

    def test_unexpected_status_becomes_pending(self):
        self.insert_agency(1, "archived")
        mig.upgrade()
        self.assertEqual(self.agency_status(1), "pending")

    def test_ambiguous_value_is_never_promoted_to_active(self):
        for index, status in enumerate((None, "", "  ", "archived", "approved_pending"), start=1):
            self.insert_agency(index, status)
        mig.upgrade()
        for index in range(1, 6):
            with self.subTest(agency=index):
                self.assertNotEqual(self.agency_status(index), "active")
                self.assertEqual(self.agency_status(index), "pending")


class PreserveAndIdempotenceTests(MigrationBase):
    def test_application_records_are_preserved(self):
        self.insert_agency(1, "inactive")
        self.insert_application(1, 1, "APPROVED", "2026-01-01 00:00:00")
        self.insert_application(2, 1, "REJECTED", "2026-02-01 00:00:00")
        before = self.application_rows()
        mig.upgrade()
        self.assertEqual(self.application_rows(), before)

    def test_upgrade_is_idempotent(self):
        self.insert_agency(1, "inactive")
        self.insert_agency(2, "approved")
        self.insert_agency(3, "active")
        self.insert_agency(4, None)
        self.insert_application(1, 1, "APPROVED", "2026-01-01 00:00:00")
        mig.upgrade()
        first = (self.statuses(), self.application_rows())
        mig.upgrade()
        self.assertEqual((self.statuses(), self.application_rows()), first)

    def test_does_not_create_or_delete_agencies(self):
        self.insert_agency(1, "inactive")
        self.insert_agency(2, "deleted")
        mig.upgrade()
        rows = self.conn.exec_driver_sql("SELECT id FROM agencies ORDER BY id").fetchall()
        self.assertEqual([row[0] for row in rows], [1, 2])


class DowngradeTests(MigrationBase):
    def test_downgrade_does_not_rewrite_data(self):
        self.insert_agency(1, "inactive")
        self.insert_agency(2, "approved")
        self.insert_application(1, 1, "APPROVED", "2026-01-01 00:00:00")
        mig.upgrade()
        after_upgrade = self.statuses()
        mig.downgrade()
        self.assertEqual(self.statuses(), after_upgrade)
        self.assertEqual(self.agency_status(1), "active")
        self.assertEqual(self.agency_status(2), "active")

    def test_downgrade_preserves_application_history(self):
        self.insert_agency(1, "inactive")
        self.insert_application(1, 1, "REJECTED", "2026-01-01 00:00:00")
        before = self.application_rows()
        mig.upgrade()
        mig.downgrade()
        self.assertEqual(self.application_rows(), before)


if __name__ == "__main__":
    unittest.main()
