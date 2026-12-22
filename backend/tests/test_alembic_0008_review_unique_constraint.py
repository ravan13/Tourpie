"""Tests for alembic revision ``0008_review_unique_constraint``.

The revision is loaded directly from its file (its module name starts with a
digit, so it cannot be imported normally). ``upgrade()`` / ``downgrade()`` are
driven against an isolated in-memory SQLite database whose ``users``,
``packages`` and ``reviews`` tables are created in their pre-migration shape,
carrying the non-unique foreign-key indexes added by revision 0006 plus a
representative unrelated index. No production or external database is
contacted, and no PostgreSQL connection is used.

The duplicate pre-check is plain SQL executed through the migration bind, so it
runs unchanged here on SQLite and in production on PostgreSQL.

Run with:
    backend/.venv/Scripts/python.exe tests/test_alembic_0008_review_unique_constraint.py
"""

import importlib.util
import re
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
    / "0008_review_unique_constraint.py"
)

_spec = importlib.util.spec_from_file_location("rev_0008_review_unique_constraint", REVISION_PATH)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


# Minimal pre-migration schema: the three affected tables plus representative
# indexes, so the tests can prove the revision only adds its own index and
# disturbs nothing else.
_PRE_MIGRATION_DDL = (
    "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL)",
    "CREATE TABLE packages (id INTEGER PRIMARY KEY, title VARCHAR NOT NULL)",
    """
    CREATE TABLE reviews (
        id INTEGER PRIMARY KEY,
        user_id INTEGER REFERENCES users(id),
        package_id INTEGER REFERENCES packages(id),
        rating INTEGER,
        comment TEXT
    )
    """,
    "CREATE INDEX ix_users_email ON users (email)",
    "CREATE INDEX ix_reviews_user_id ON reviews (user_id)",
    "CREATE INDEX ix_reviews_package_id ON reviews (package_id)",
)

_ALL_TABLES = ("users", "packages", "reviews")


class FakeOp:
    """Records the DDL Alembic would have emitted, without a live bind.

    ``get_bind()`` returns ``None`` to model Alembic's offline (``--sql``) mode.
    """

    def __init__(self, offline=False):
        self.created = []
        self._offline = offline

    def get_bind(self):
        return None if self._offline else object()

    def create_index(self, name, table, columns, unique=False, **kwargs):
        self.created.append((name, table, tuple(columns), bool(unique)))

    def drop_index(self, name, table_name=None, **kwargs):
        self.created.append(("drop", name, table_name))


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
    def insert_review(self, review_id, user_id, package_id, rating=5, comment="c"):
        self.conn.exec_driver_sql(
            "INSERT INTO reviews (id, user_id, package_id, rating, comment) "
            "VALUES (?, ?, ?, ?, ?)",
            (review_id, user_id, package_id, rating, comment),
        )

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


class RevisionWiringTests(unittest.TestCase):
    def test_revision_id(self):
        self.assertEqual(mig.revision, "0008_review_unique_constraint")

    def test_parent_revision_is_0007(self):
        self.assertEqual(mig.down_revision, "0007_normalize_agency_status")

    def test_target_index_identity(self):
        self.assertEqual(mig.INDEX_NAME, "uq_reviews_user_package")
        self.assertEqual(mig.TABLE_NAME, "reviews")
        self.assertEqual(mig.COLUMNS, ("user_id", "package_id"))

    def test_revision_does_not_import_application_models(self):
        source = REVISION_PATH.read_text(encoding="utf-8")
        self.assertNotRegex(source, r"^\s*from\s+app\b", re.MULTILINE)
        self.assertNotRegex(source, r"^\s*import\s+app\b", re.MULTILINE)


class UpgradeTests(MigrationBase):
    def test_upgrade_creates_named_unique_composite_index(self):
        mig.upgrade()
        unique, _origin, columns = self.index_meta("reviews")[mig.INDEX_NAME]
        self.assertTrue(unique)
        self.assertEqual(columns, ("user_id", "package_id"))

    def test_upgrade_leaves_unrelated_indexes_untouched(self):
        mig.upgrade()
        reviews = self.index_meta("reviews")
        self.assertIn("ix_reviews_user_id", reviews)
        self.assertIn("ix_reviews_package_id", reviews)
        self.assertIn("ix_users_email", self.index_meta("users"))
        self.assertEqual(reviews["ix_reviews_user_id"][2], ("user_id",))
        self.assertEqual(reviews["ix_reviews_package_id"][2], ("package_id",))

    def test_duplicate_pairs_block_the_migration(self):
        self.insert_review(1, user_id=1, package_id=2)
        self.insert_review(2, user_id=1, package_id=2)

        with self.assertRaises(mig.DuplicateReviewError) as ctx:
            mig.upgrade()

        message = str(ctx.exception)
        self.assertIn(mig.INDEX_NAME, message)
        self.assertIn("duplicate group(s)", message)
        self.assertIn("reviews(user_id, package_id)", message)
        self.assertIn("manually", message)
        # Nothing was created.
        self.assertNotIn(mig.INDEX_NAME, self.index_meta("reviews"))

    def test_distinct_pairs_do_not_block_the_migration(self):
        self.insert_review(1, user_id=1, package_id=2)
        self.insert_review(2, user_id=1, package_id=3)
        self.insert_review(3, user_id=2, package_id=2)

        mig.upgrade()

        self.assertIn(mig.INDEX_NAME, self.index_meta("reviews"))

    def test_null_keys_are_exempt_from_the_duplicate_check(self):
        # A unique index permits multiple NULL keys, so two rows sharing a NULL
        # package_id are not a conflict and must not abort the migration.
        self.insert_review(1, user_id=1, package_id=None)
        self.insert_review(2, user_id=1, package_id=None)

        mig.upgrade()

        self.assertIn(mig.INDEX_NAME, self.index_meta("reviews"))


class DowngradeTests(MigrationBase):
    def test_downgrade_removes_only_the_new_index(self):
        mig.upgrade()
        mig.downgrade()
        self.assertNotIn(mig.INDEX_NAME, self.index_meta("reviews"))

    def test_downgrade_leaves_every_other_index_untouched(self):
        before = self.all_indexes()
        mig.upgrade()
        mig.downgrade()
        self.assertEqual(before, self.all_indexes())

    def test_index_absent_before_upgrade(self):
        self.assertNotIn(mig.INDEX_NAME, self.index_meta("reviews"))


class OfflineGuardTests(unittest.TestCase):
    def test_offline_mode_is_rejected_without_ddl(self):
        fake = FakeOp(offline=True)
        real_op = mig.op
        mig.op = fake
        try:
            with self.assertRaises(RuntimeError) as ctx:
                mig.upgrade()
            self.assertIn("--sql", str(ctx.exception))
            self.assertEqual(fake.created, [])
        finally:
            mig.op = real_op


if __name__ == "__main__":
    unittest.main()
