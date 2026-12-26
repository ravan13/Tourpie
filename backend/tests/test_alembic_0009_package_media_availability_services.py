"""Tests for alembic revision ``0009_package_media_availability_services``.

The revision is loaded directly from its file (its module name starts with a
digit, so it cannot be imported normally). ``upgrade()`` / ``downgrade()`` are
driven against an isolated in-memory SQLite database whose ``packages`` table is
created in its pre-migration shape, plus a representative unrelated index. No
production, hosted or PostgreSQL database is contacted.

SQLite has no ``DROP COLUMN`` on older engines, so the downgrade in this revision
falls back to Alembic batch mode for the two ``packages`` columns; these tests
exercise that path as well as the plain ``create_table`` / ``create_index`` DDL.

Run with:
    backend/.venv/Scripts/python.exe tests/test_alembic_0009_package_media_availability_services.py
"""

import importlib.util
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from alembic.migration import MigrationContext  # noqa: E402
from alembic.operations import Operations  # noqa: E402

VERSIONS_DIR = Path(__file__).resolve().parents[1] / "alembic" / "versions"
REVISION_PATH = VERSIONS_DIR / "0009_package_media_availability_services.py"

_spec = importlib.util.spec_from_file_location("rev_0009_package_media_availability_services", REVISION_PATH)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


# Minimal pre-migration schema: ``packages`` in its pre-0009 shape plus a
# representative unrelated index, so the revision can be shown to add only its
# own objects and to leave everything else intact through upgrade and downgrade.
_PRE_MIGRATION_DDL = (
    """
    CREATE TABLE packages (
        id INTEGER PRIMARY KEY,
        title VARCHAR NOT NULL
    )
    """,
    "CREATE INDEX ix_packages_title ON packages (title)",
)

_AVAILABILITY_COLUMNS = (
    "id",
    "package_id",
    "date",
    "is_blocked",
    "capacity_override",
    "created_at",
    "updated_at",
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

    # --- introspection helpers ------------------------------------------
    def tables(self):
        return {
            row[0]
            for row in self.conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }

    def columns(self, table):
        return [row[1] for row in self.conn.exec_driver_sql("PRAGMA table_info(%s)" % table)]

    def index_columns(self, name):
        return [
            row[2] for row in self.conn.exec_driver_sql("PRAGMA index_info(%s)" % name)
        ]

    def index_meta(self, table):
        meta = {}
        for row in self.conn.exec_driver_sql("PRAGMA index_list(%s)" % table):
            # PRAGMA row: (seq, name, unique, origin, partial)
            meta[row[1]] = (bool(row[2]), row[3], tuple(self.index_columns(row[1])))
        return meta

    def foreign_keys(self, table):
        return [
            (row[2], row[3], row[4])
            for row in self.conn.exec_driver_sql("PRAGMA foreign_key_list(%s)" % table)
        ]

    def insert_availability(self, package_id, date, is_blocked=0, capacity_override=None):
        self.conn.exec_driver_sql(
            "INSERT INTO package_availability "
            "(package_id, date, is_blocked, capacity_override) VALUES (?, ?, ?, ?)",
            (package_id, date, is_blocked, capacity_override),
        )


class RevisionWiringTests(unittest.TestCase):
    def test_revision_id(self):
        self.assertEqual(mig.revision, "0009_package_media_availability_services")

    def test_parent_revision_is_0008(self):
        self.assertEqual(mig.down_revision, "0008_review_unique_constraint")

    def test_revision_does_not_import_application_models(self):
        source = REVISION_PATH.read_text(encoding="utf-8")
        self.assertNotRegex(source, r"^\s*from\s+app\b", re.MULTILINE)
        self.assertNotRegex(source, r"^\s*import\s+app\b", re.MULTILINE)


class MigrationChainTests(unittest.TestCase):
    """The versions directory must stay a single linear chain with one head."""

    @classmethod
    def setUpClass(cls):
        cls.revisions = {}
        cls.parents = {}
        for path in VERSIONS_DIR.glob("*.py"):
            source = path.read_text(encoding="utf-8")
            rev = re.search(r'^revision:\s*str\s*=\s*"([^"]+)"', source, re.MULTILINE)
            parent = re.search(r'^down_revision:\s*Union\[str,\s*None\]\s*=\s*"([^"]+)"', source, re.MULTILINE)
            if rev is None:
                continue
            cls.revisions[rev.group(1)] = path.name
            cls.parents[rev.group(1)] = parent.group(1) if parent else None

    def test_0009_parents_0008(self):
        self.assertEqual(self.parents["0009_package_media_availability_services"], "0008_review_unique_constraint")

    def test_single_head(self):
        parents = set(self.parents.values())
        heads = [rev for rev in self.revisions if rev not in parents]
        self.assertEqual(heads, ["0010_destinations"])

    def test_root_and_uniqueness(self):
        roots = [rev for rev, parent in self.parents.items() if parent is None]
        self.assertEqual(roots, ["0001_baseline"])
        # Every parent resolves to a known revision (no dangling references).
        for parent in set(self.parents.values()):
            if parent is not None:
                self.assertIn(parent, self.revisions)


class UpgradeTests(MigrationBase):
    def test_adds_package_service_columns(self):
        self.assertNotIn("included_services", self.columns("packages"))

        mig.upgrade()

        columns = self.columns("packages")
        self.assertIn("included_services", columns)
        self.assertIn("excluded_services", columns)

    def test_service_columns_are_nullable_text(self):
        mig.upgrade()

        info = {row[1]: (row[2], bool(row[3])) for row in self.conn.exec_driver_sql("PRAGMA table_info(packages)")}
        self.assertFalse(info["included_services"][1])
        self.assertFalse(info["excluded_services"][1])

    def test_creates_availability_table_with_expected_columns(self):
        self.assertNotIn("package_availability", self.tables())

        mig.upgrade()

        self.assertIn("package_availability", self.tables())
        self.assertEqual(tuple(self.columns("package_availability")), _AVAILABILITY_COLUMNS)

    def test_availability_foreign_key_targets_packages(self):
        mig.upgrade()

        self.assertEqual(self.foreign_keys("package_availability"), [("packages", "package_id", "id")])

    def test_creates_unique_composite_index(self):
        mig.upgrade()

        unique, _origin, columns = self.index_meta("package_availability")[mig.UNIQUE_INDEX_NAME]
        self.assertTrue(unique)
        self.assertEqual(columns, ("package_id", "date"))

    def test_creates_lookup_indexes(self):
        mig.upgrade()

        meta = self.index_meta("package_availability")
        for index_name, column in mig.LOOKUP_INDEXES:
            self.assertIn(index_name, meta)
            self.assertFalse(meta[index_name][0])
            self.assertEqual(meta[index_name][2], (column,))

    def test_unique_package_date_is_enforced(self):
        mig.upgrade()

        self.insert_availability(1, "2026-05-01", is_blocked=1)
        with self.assertRaises(IntegrityError):
            self.insert_availability(1, "2026-05-01", is_blocked=0)
        self.conn.rollback()

    def test_distinct_packages_may_share_a_date(self):
        mig.upgrade()

        self.insert_availability(1, "2026-05-01")
        self.insert_availability(2, "2026-05-01")
        rows = self.conn.exec_driver_sql(
            "SELECT COUNT(*) FROM package_availability WHERE date = '2026-05-01'"
        ).scalar()
        self.assertEqual(rows, 2)

    def test_same_package_may_have_distinct_dates(self):
        mig.upgrade()

        self.insert_availability(1, "2026-05-01")
        self.insert_availability(1, "2026-05-02")
        rows = self.conn.exec_driver_sql(
            "SELECT COUNT(*) FROM package_availability WHERE package_id = 1"
        ).scalar()
        self.assertEqual(rows, 2)

    def test_upgrade_leaves_unrelated_index_untouched(self):
        before = self.index_meta("packages")

        mig.upgrade()

        self.assertIn("ix_packages_title", self.index_meta("packages"))
        self.assertEqual(self.index_meta("packages")["ix_packages_title"], before["ix_packages_title"])


class DowngradeTests(MigrationBase):
    def test_downgrade_removes_the_availability_table(self):
        mig.upgrade()
        mig.downgrade()

        self.assertNotIn("package_availability", self.tables())

    def test_downgrade_removes_the_new_indexes_with_the_table(self):
        mig.upgrade()
        mig.downgrade()

        # The whole table is gone, so none of its indexes survive.
        for index_name, _column in mig.LOOKUP_INDEXES:
            self.assertEqual(
                self.conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name = ?",
                    (index_name,),
                ).scalar(),
                0,
            )
        self.assertEqual(
            self.conn.exec_driver_sql(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name = ?",
                (mig.UNIQUE_INDEX_NAME,),
            ).scalar(),
            0,
        )

    def test_downgrade_removes_the_new_columns(self):
        mig.upgrade()
        mig.downgrade()

        columns = self.columns("packages")
        self.assertNotIn("included_services", columns)
        self.assertNotIn("excluded_services", columns)

    def test_downgrade_removes_only_objects_created_here(self):
        before = self.columns("packages")
        before_indexes = self.index_meta("packages")

        mig.upgrade()
        mig.downgrade()

        self.assertEqual(self.columns("packages"), before)
        self.assertEqual(self.index_meta("packages"), before_indexes)
        self.assertIn("ix_packages_title", self.index_meta("packages"))

    def test_downgrade_preserves_existing_package_rows(self):
        self.conn.exec_driver_sql("INSERT INTO packages (id, title) VALUES (1, 'keep me')")

        mig.upgrade()
        mig.downgrade()

        title = self.conn.exec_driver_sql("SELECT title FROM packages WHERE id = 1").scalar()
        self.assertEqual(title, "keep me")


if __name__ == "__main__":
    unittest.main(verbosity=2)
