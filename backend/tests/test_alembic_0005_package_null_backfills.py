"""SQLite tests for alembic revision ``0005_package_null_backfills``.

The revision is loaded directly from its file (its module name starts with a
digit, so it cannot be imported normally). ``upgrade()`` / ``downgrade()`` are
driven against an isolated in-memory SQLite database whose ``packages`` table is
created in the pre-migration, nullable shape. No production or external database
is contacted, and no PostgreSQL connection is used.

SQLite has no ``ALTER COLUMN``, so the revision falls back to Alembic batch mode,
which recreates ``packages`` (create temp table, copy rows, drop old, rename).
The pre-migration schema therefore also carries a representative index and the
``packages.agency_id`` foreign key, and ``StructurePreservationTests`` asserts
that the index (definition + columns), the foreign key and the primary key all
survive both ``upgrade()`` and ``downgrade()``.

PostgreSQL compatibility of this revision is *not* exercised here: the project
ships no PostgreSQL test/rehearsal harness. The PostgreSQL branch of
``_set_nullable`` is a plain ``ALTER COLUMN`` and is intentionally not covered by
these tests.

Run with:
    backend/.venv/Scripts/python.exe tests/test_alembic_0005_package_null_backfills.py
"""

import datetime
import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from alembic.migration import MigrationContext  # noqa: E402
from alembic.operations import Operations  # noqa: E402

REVISION_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "0005_package_null_backfills.py"
)

_spec = importlib.util.spec_from_file_location("rev_0005_package_null_backfills", REVISION_PATH)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


# Minimal pre-migration schema: only the structures the revision touches (all
# nullable) plus a representative index and the ``agency_id`` foreign key. These
# extra structures exist so the SQLite batch rebuild can be shown to preserve
# them; they are not otherwise used by the revision.
_PRE_MIGRATION_DDL = (
    """
    CREATE TABLE agencies (
        id INTEGER PRIMARY KEY,
        name VARCHAR NOT NULL
    )
    """,
    """
    CREATE TABLE packages (
        id INTEGER PRIMARY KEY,
        title VARCHAR NOT NULL,
        price FLOAT NOT NULL,
        status VARCHAR,
        created_at DATETIME,
        updated_at DATETIME,
        agency_id INTEGER REFERENCES agencies(id)
    )
    """,
    "CREATE INDEX ix_packages_status ON packages (status)",
    "CREATE INDEX ix_packages_agency_id ON packages (agency_id)",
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
    def insert(self, title, status, created_at, updated_at, agency_id=None):
        self.conn.exec_driver_sql(
            "INSERT INTO packages (title, price, status, created_at, updated_at, agency_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (title, 10.0, status, created_at, updated_at, agency_id),
        )

    def insert_agency(self, name, agency_id=None):
        if agency_id is None:
            self.conn.exec_driver_sql("INSERT INTO agencies (name) VALUES (?)", (name,))
        else:
            self.conn.exec_driver_sql(
                "INSERT INTO agencies (id, name) VALUES (?, ?)", (agency_id, name)
            )

    def row(self, title):
        return self.conn.exec_driver_sql(
            "SELECT status, created_at, updated_at FROM packages WHERE title = ?",
            (title,),
        ).fetchone()

    def agency_of(self, title):
        return self.conn.exec_driver_sql(
            "SELECT agency_id FROM packages WHERE title = ?", (title,)
        ).fetchone()[0]

    def not_null_flags(self):
        rows = self.conn.exec_driver_sql("PRAGMA table_info(packages)").fetchall()
        # PRAGMA row: (cid, name, type, notnull, dflt_value, pk)
        return {row[1]: bool(row[3]) for row in rows}

    # --- structure introspection ----------------------------------------
    def index_columns(self, name):
        """Ordered column names backing the named index."""
        return [
            row[2]
            for row in self.conn.exec_driver_sql("PRAGMA index_info(%s)" % name)
        ]

    def index_meta(self):
        """``{name: (unique, origin, columns)}`` for every index on ``packages``."""
        meta = {}
        for row in self.conn.exec_driver_sql("PRAGMA index_list(packages)"):
            # PRAGMA row: (seq, name, unique, origin, partial)
            meta[row[1]] = (bool(row[2]), row[3], tuple(self.index_columns(row[1])))
        return meta

    def foreign_keys(self):
        """``[(referenced_table, from_column, to_column)]`` for ``packages``."""
        return [
            (row[2], row[3], row[4])
            for row in self.conn.exec_driver_sql("PRAGMA foreign_key_list(packages)")
        ]

    def primary_key(self):
        """Ordered primary-key column names of ``packages``."""
        return [
            row[1]
            for row in self.conn.exec_driver_sql("PRAGMA table_info(packages)")
            if row[5]
        ]

    def structure_snapshot(self):
        """Indexes, foreign keys and primary key of ``packages`` (data-independent)."""
        return {
            "indexes": {
                name: meta
                for name, meta in self.index_meta().items()
                if name.startswith("ix_")
            },
            "foreign_keys": self.foreign_keys(),
            "primary_key": self.primary_key(),
        }


class RevisionMetadataTests(unittest.TestCase):
    def test_revision_identifiers(self):
        self.assertEqual(mig.revision, "0005_package_null_backfills")
        self.assertEqual(mig.down_revision, "0004_reconcile_model_indexes")


class UpgradeTests(MigrationBase):
    def test_null_status_backfilled_to_active(self):
        self.insert("n", None, None, None)

        mig.upgrade()

        status, created_at, updated_at = self.row("n")
        self.assertEqual(status, "active")
        self.assertIsNotNone(created_at)
        self.assertIsNotNone(updated_at)

    def test_existing_values_are_preserved(self):
        self.insert("k", "archived", "2020-01-02 03:04:05", "2020-01-02 03:04:05")

        mig.upgrade()

        status, created_at, updated_at = self.row("k")
        self.assertEqual(status, "archived")
        self.assertEqual(created_at, "2020-01-02 03:04:05")
        self.assertEqual(updated_at, "2020-01-02 03:04:05")

    def test_mixed_rows_backfill_only_nulls(self):
        self.insert("nulls", None, None, None)
        self.insert("set", "draft", "2021-05-06 07:08:09", "2019-01-01 00:00:00")

        mig.upgrade()

        self.assertEqual(self.row("nulls")[0], "active")
        self.assertIsNotNone(self.row("nulls")[1])
        self.assertIsNotNone(self.row("nulls")[2])

        self.assertEqual(self.row("set")[0], "draft")
        self.assertEqual(self.row("set")[1], "2021-05-06 07:08:09")
        self.assertEqual(self.row("set")[2], "2019-01-01 00:00:00")

    def test_timestamp_is_current_utc(self):
        before = datetime.datetime.now(datetime.timezone.utc)
        self.insert("n", None, None, None)

        mig.upgrade()

        created_at = self.row("n")[1]
        parsed = datetime.datetime.fromisoformat(created_at)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        self.assertLess(abs(parsed - before), datetime.timedelta(seconds=60))

    def test_columns_are_not_null_after_upgrade(self):
        mig.upgrade()

        flags = self.not_null_flags()
        self.assertTrue(flags["status"])
        self.assertTrue(flags["created_at"])
        self.assertTrue(flags["updated_at"])

    def test_columns_reject_new_nulls_after_upgrade(self):
        mig.upgrade()

        with self.assertRaises(IntegrityError):
            self.conn.exec_driver_sql(
                "INSERT INTO packages (title, price, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("bad", 1.0, None, None, None),
            )
        self.conn.rollback()

    def test_nullable_columns_on_other_fields_are_untouched(self):
        # ``start_date`` / ``end_date`` must never be referenced by this revision.
        self.assertEqual(
            [column for column, _type in mig._NOT_NULL_COLUMNS],
            ["status", "created_at", "updated_at"],
        )
        code = REVISION_PATH.read_text(encoding="utf-8").replace(mig.__doc__ or "", "")
        self.assertNotIn("start_date", code)
        self.assertNotIn("end_date", code)


class DowngradeTests(MigrationBase):
    def test_downgrade_restores_nullable_and_preserves_data(self):
        self.insert("n", None, None, None)
        self.insert("k", "archived", "2020-01-02 03:04:05", "2020-01-02 03:04:05")

        mig.upgrade()
        mig.downgrade()

        flags = self.not_null_flags()
        self.assertFalse(flags["status"])
        self.assertFalse(flags["created_at"])
        self.assertFalse(flags["updated_at"])

        self.assertEqual(self.row("n")[0], "active")
        self.assertEqual(self.row("k")[0], "archived")
        self.assertEqual(self.row("k")[1], "2020-01-02 03:04:05")

    def test_null_can_be_inserted_again_after_downgrade(self):
        mig.upgrade()
        mig.downgrade()

        self.insert("null", None, None, None)
        self.assertEqual(self.row("null")[0], None)

    def test_downgrade_changes_no_values(self):
        self.insert("k", "active", "2022-02-02 02:02:02", "2022-02-02 02:02:02")

        mig.upgrade()
        self.assertEqual(self.row("k")[1:], ("2022-02-02 02:02:02", "2022-02-02 02:02:02"))
        mig.downgrade()

        self.assertEqual(self.row("k"), ("active", "2022-02-02 02:02:02", "2022-02-02 02:02:02"))


class StructurePreservationTests(MigrationBase):
    """SQLite batch mode rebuilds ``packages``; existing structures must survive.

    ``_set_nullable`` uses ``batch_alter_table`` on SQLite, which creates a temp
    table, copies rows, drops the original and renames. A representative index and
    the ``agency_id`` foreign key are pre-created so the rebuild can be shown to
    preserve them.
    """

    def test_index_preserved_after_upgrade(self):
        before = self.index_meta()
        self.assertIn("ix_packages_status", before)
        self.assertIn("ix_packages_agency_id", before)

        mig.upgrade()

        after = self.index_meta()
        self.assertIn("ix_packages_status", after)
        self.assertIn("ix_packages_agency_id", after)
        self.assertEqual(
            {k for k in after if k.startswith("ix_")},
            {k for k in before if k.startswith("ix_")},
        )

    def test_index_definition_and_columns_unchanged_after_upgrade(self):
        before = self.structure_snapshot()["indexes"]

        mig.upgrade()

        after = self.structure_snapshot()["indexes"]
        self.assertEqual(after["ix_packages_status"], before["ix_packages_status"])
        self.assertEqual(after["ix_packages_agency_id"], before["ix_packages_agency_id"])
        # Explicit shape: non-unique, created index, exact columns.
        self.assertEqual(after["ix_packages_status"], (False, "c", ("status",)))
        self.assertEqual(after["ix_packages_agency_id"], (False, "c", ("agency_id",)))

    def test_foreign_key_preserved_after_upgrade(self):
        before = self.foreign_keys()
        self.assertEqual(before, [("agencies", "agency_id", "id")])

        mig.upgrade()

        self.assertEqual(self.foreign_keys(), before)

    def test_primary_key_preserved_after_upgrade(self):
        self.assertEqual(self.primary_key(), ["id"])

        mig.upgrade()

        self.assertEqual(self.primary_key(), ["id"])
        # The key is still enforced: a duplicate id is rejected.
        self.conn.exec_driver_sql(
            "INSERT INTO packages (id, title, price, status, created_at, updated_at) "
            "VALUES (1, 'a', 1.0, 'active', '2020-01-01 00:00:00', '2020-01-01 00:00:00')"
        )
        with self.assertRaises(IntegrityError):
            self.conn.exec_driver_sql(
                "INSERT INTO packages (id, title, price, status, created_at, updated_at) "
                "VALUES (1, 'b', 2.0, 'active', '2020-01-01 00:00:00', '2020-01-01 00:00:00')"
            )
        self.conn.rollback()

    def test_structures_preserved_after_downgrade(self):
        before = self.structure_snapshot()

        mig.upgrade()
        mig.downgrade()

        self.assertEqual(self.structure_snapshot(), before)

    def test_data_unchanged_apart_from_backfill(self):
        self.insert_agency("Agency")
        self.insert("nulls", None, None, None, agency_id=1)
        self.insert("set", "draft", "2021-05-06 07:08:09", "2019-01-01 00:00:00", agency_id=1)

        mig.upgrade()

        # Only NULL targets were written; the full row keeps its agency FK.
        self.assertEqual(self.row("nulls")[0], "active")
        self.assertIsNotNone(self.row("nulls")[1])
        self.assertIsNotNone(self.row("nulls")[2])
        self.assertEqual(self.agency_of("nulls"), 1)
        self.assertEqual(self.row("set"), ("draft", "2021-05-06 07:08:09", "2019-01-01 00:00:00"))
        self.assertEqual(self.agency_of("set"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
