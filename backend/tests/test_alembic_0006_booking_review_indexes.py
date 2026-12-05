"""SQLite tests for alembic revision ``0006_booking_review_indexes``.

The revision is loaded directly from its file (its module name starts with a
digit, so it cannot be imported normally). ``upgrade()`` / ``downgrade()`` are
driven against an isolated in-memory SQLite database whose ``users``,
``packages``, ``bookings`` and ``reviews`` tables are created in their
pre-migration shape, carrying representative unrelated indexes and foreign
keys. No production or external database is contacted, and no PostgreSQL
connection is used.

Run with:
    backend/.venv/Scripts/python.exe tests/test_alembic_0006_booking_review_indexes.py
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
    / "0006_booking_review_indexes.py"
)

_spec = importlib.util.spec_from_file_location("rev_0006_booking_review_indexes", REVISION_PATH)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


# The five indexes this revision owns, as (table, name, column).
EXPECTED_INDEXES = (
    ("users", "ix_users_agency_id", "agency_id"),
    ("bookings", "ix_bookings_user_id", "user_id"),
    ("bookings", "ix_bookings_package_id", "package_id"),
    ("reviews", "ix_reviews_user_id", "user_id"),
    ("reviews", "ix_reviews_package_id", "package_id"),
)

# Minimal pre-migration schema: the four affected tables plus representative
# unrelated indexes and foreign keys, so the tests can prove the revision only
# adds its own indexes and disturbs nothing else.
_PRE_MIGRATION_DDL = (
    """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        email VARCHAR NOT NULL,
        agency_id INTEGER
    )
    """,
    """
    CREATE TABLE packages (
        id INTEGER PRIMARY KEY,
        title VARCHAR NOT NULL,
        agency_id INTEGER
    )
    """,
    """
    CREATE TABLE bookings (
        id INTEGER PRIMARY KEY,
        user_id INTEGER REFERENCES users(id),
        package_id INTEGER REFERENCES packages(id)
    )
    """,
    """
    CREATE TABLE reviews (
        id INTEGER PRIMARY KEY,
        user_id INTEGER REFERENCES users(id),
        package_id INTEGER REFERENCES packages(id)
    )
    """,
    "CREATE INDEX ix_users_email ON users (email)",
    "CREATE INDEX ix_packages_agency_id ON packages (agency_id)",
    "CREATE INDEX ix_bookings_id_unrelated ON bookings (id)",
)

_ALL_TABLES = ("users", "packages", "bookings", "reviews")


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
    def index_columns(self, name):
        """Ordered column names backing the named index."""
        return [
            row[2]
            for row in self.conn.exec_driver_sql("PRAGMA index_info(%s)" % name)
        ]

    def index_meta(self, table):
        """``{name: (unique, origin, columns)}`` for every index on ``table``."""
        meta = {}
        for row in self.conn.exec_driver_sql("PRAGMA index_list(%s)" % table):
            meta[row[1]] = (bool(row[2]), row[3], tuple(self.index_columns(row[1])))
        return meta

    def all_indexes(self):
        return {table: self.index_meta(table) for table in _ALL_TABLES}

    def foreign_keys(self, table):
        """``[(referenced_table, from_column, to_column)]`` for ``table``."""
        return [
            (row[2], row[3], row[4])
            for row in self.conn.exec_driver_sql("PRAGMA foreign_key_list(%s)" % table)
        ]

    def snapshot(self):
        return {
            "indexes": self.all_indexes(),
            "foreign_keys": {table: self.foreign_keys(table) for table in _ALL_TABLES},
        }


class RevisionWiringTests(unittest.TestCase):
    def test_revision_id(self):
        self.assertEqual(mig.revision, "0006_booking_review_indexes")

    def test_parent_revision_is_0005(self):
        self.assertEqual(mig.down_revision, "0005_package_null_backfills")

    def test_manifest_matches_expected_five_indexes(self):
        self.assertCountEqual(mig.INDEXES, EXPECTED_INDEXES)
        self.assertEqual(len(mig.INDEXES), 5)


class UpgradeTests(MigrationBase):
    def test_upgrade_creates_all_five_indexes(self):
        mig.upgrade()
        for table, name, _column in EXPECTED_INDEXES:
            with self.subTest(index=name):
                self.assertIn(name, self.all_indexes()[table])

    def test_created_indexes_are_non_unique_and_single_column(self):
        mig.upgrade()
        for table, name, column in EXPECTED_INDEXES:
            with self.subTest(index=name):
                unique, _origin, columns = self.all_indexes()[table][name]
                self.assertFalse(unique)
                self.assertEqual(columns, (column,))

    def test_upgrade_leaves_unrelated_indexes_untouched(self):
        mig.upgrade()
        indexes = self.all_indexes()
        self.assertIn("ix_users_email", indexes["users"])
        self.assertIn("ix_packages_agency_id", indexes["packages"])
        self.assertIn("ix_bookings_id_unrelated", indexes["bookings"])
        self.assertEqual(indexes["users"]["ix_users_email"][2], ("email",))
        self.assertEqual(indexes["packages"]["ix_packages_agency_id"][2], ("agency_id",))

    def test_upgrade_adds_no_foreign_keys(self):
        before = {table: self.foreign_keys(table) for table in _ALL_TABLES}
        mig.upgrade()
        after = {table: self.foreign_keys(table) for table in _ALL_TABLES}
        self.assertEqual(before, after)


class DowngradeTests(MigrationBase):
    def test_downgrade_removes_exactly_the_five_indexes(self):
        mig.upgrade()
        mig.downgrade()
        for table, name, _column in EXPECTED_INDEXES:
            with self.subTest(index=name):
                self.assertNotIn(name, self.all_indexes()[table])

    def test_downgrade_leaves_unrelated_indexes_and_fks_untouched(self):
        before = self.snapshot()
        mig.upgrade()
        mig.downgrade()
        after = self.snapshot()
        self.assertEqual(before, after)

    def test_indexes_absent_before_upgrade(self):
        for table, name, _column in EXPECTED_INDEXES:
            with self.subTest(index=name):
                self.assertNotIn(name, self.all_indexes()[table])


class FrozenManifestContractTests(unittest.TestCase):
    """The 0004 manifest is frozen and must not gain revision 0006's indexes."""

    def _load_0004(self):
        path = (
            Path(__file__).resolve().parents[1]
            / "alembic"
            / "versions"
            / "0004_reconcile_model_indexes.py"
        )
        spec = importlib.util.spec_from_file_location("rev_0004_reconcile_model_indexes", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_0004_manifest_does_not_contain_0006_indexes(self):
        rev_0004 = self._load_0004()
        for _table, name, _column in EXPECTED_INDEXES:
            with self.subTest(index=name):
                self.assertNotIn(name, rev_0004.MANIFEST_INDEX_NAMES)

    def test_0006_does_not_import_application_models(self):
        for line in REVISION_PATH.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            self.assertFalse(stripped.startswith("from app"))
            self.assertFalse(stripped.startswith("import app"))


if __name__ == "__main__":
    unittest.main()
