"""Offline tests for alembic revision 0004_reconcile_model_indexes.

The revision is loaded directly from its file (its module name starts with a
digit, so it cannot be imported normally). Every test works against scripted
catalog snapshots: no database is contacted, no migration runs, and no real DDL
is executed. A fake Alembic ``op`` records what would have run so tests can
assert that preflight failures produce no DDL at all.

Run with:
    backend/.venv/Scripts/python.exe tests/test_alembic_0004_reconcile_indexes.py
"""

import importlib.util
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models import Base  # noqa: E402

REVISION_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "0004_reconcile_model_indexes.py"
)

_spec = importlib.util.spec_from_file_location("rev_0004_reconcile_model_indexes", REVISION_PATH)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


def _nullable(table, column):
    return bool(Base.metadata.tables[table].c[column].nullable)


def index_entry(table, columns, unique, *, valid=True, primary=False, method="btree",
                is_expression=False, is_partial=False, include_columns=()):
    return {
        "table": table,
        "unique": unique,
        "valid": valid,
        "primary": primary,
        "method": method,
        "key_count": len(columns),
        "total_count": len(columns) + len(include_columns),
        "key_columns": list(columns),
        "include_columns": list(include_columns),
        "is_expression": is_expression,
        "is_partial": is_partial,
    }


def full_snapshot():
    """A catalog that already satisfies the whole manifest, exactly."""
    tables = {name: {"columns": {}, "primary_key": ("id",)} for name in mig.TABLES}

    def add_column(table, column):
        tables[table]["columns"][column] = not _nullable(table, column)

    for table, _name, column, _unique in mig.MANIFEST:
        add_column(table, column)
    for _name, table, columns in mig.OWNED_BY_0003:
        for column in columns:
            add_column(table, column)
    for _name, table, columns in mig.UNIQUE_CONSTRAINTS:
        for column in columns:
            add_column(table, column)

    indexes = {}
    for table, name, column, unique in mig.MANIFEST:
        indexes[name] = index_entry(table, [column], unique)
    for name, table, columns in mig.OWNED_BY_0003:
        indexes[name] = index_entry(table, list(columns), True)

    constraints = {
        name: {"table": table, "key_columns": list(columns)}
        for name, table, columns in mig.UNIQUE_CONSTRAINTS
    }
    return {"tables": tables, "indexes": indexes, "constraints": constraints}


class FakeContext:
    def __init__(self, offline):
        self._offline = offline

    def is_offline_mode(self):
        return self._offline


class FakeOp:
    """Records the DDL Alembic would have emitted."""

    def __init__(self, offline=False):
        self.statements = []
        self.created = []
        self._context = FakeContext(offline)

    def get_context(self):
        return self._context

    def get_bind(self):
        return None

    def execute(self, sql, *args, **kwargs):
        self.statements.append(str(sql))

    def create_index(self, name, table, columns, unique=False, **kwargs):
        self.created.append((name, table, tuple(columns), bool(unique)))


class ManifestTests(unittest.TestCase):
    def test_revision_identifiers(self):
        self.assertEqual(mig.revision, "0004_reconcile_model_indexes")
        self.assertEqual(mig.down_revision, "0003_unique_indexes")

    def test_manifest_counts(self):
        self.assertEqual(len(mig.MANIFEST), 131)
        self.assertEqual(len([e for e in mig.MANIFEST if e[3]]), 9)
        self.assertEqual(len(mig.OWNED_BY_0003), 5)
        self.assertEqual(len(mig.UNIQUE_CONSTRAINTS), 3)
        self.assertEqual(len(mig.MANIFEST) + len(mig.UNIQUE_CONSTRAINTS), 134)

    def test_manifest_names_are_unique(self):
        names = [name for _table, name, _column, _unique in mig.MANIFEST]
        self.assertEqual(len(names), len(set(names)))

    def test_all_manifest_tables_are_verified(self):
        self.assertEqual(len(mig.TABLES), 35)
        self.assertEqual(len(set(mig.TABLES)), 35)
        referenced = {table for table, _n, _c, _u in mig.MANIFEST}
        referenced |= {table for _n, table, _cols in mig.OWNED_BY_0003}
        referenced |= {table for _n, table, _cols in mig.UNIQUE_CONSTRAINTS}
        self.assertTrue(referenced.issubset(set(mig.TABLES)), referenced - set(mig.TABLES))

    def test_manifest_matches_model_metadata(self):
        metadata = Base.metadata.tables
        for table, name, column, unique in mig.MANIFEST:
            with self.subTest(index=name):
                indexes = [i for i in metadata[table].indexes if i.name == name]
                self.assertEqual(len(indexes), 1)
                self.assertEqual(tuple(indexes[0].columns.keys()), (column,))
                self.assertEqual(bool(indexes[0].unique), unique)

        single_column = {
            index.name
            for table in metadata.values()
            for index in table.indexes
            if len(index.expressions) == 1
        }
        # Revision 0006 owns five further single-column indexes that the frozen
        # 0004 manifest deliberately does not list. The model metadata inventory
        # is the union of this manifest and those explicitly named indexes.
        owned_by_0006 = [
            "ix_users_agency_id",
            "ix_bookings_user_id",
            "ix_bookings_package_id",
            "ix_reviews_user_id",
            "ix_reviews_package_id",
        ]
        # Revision 0009 owns the two single-column lookup indexes on the new
        # ``package_availability`` table; like 0006 they are deliberately absent
        # from the frozen 0004 manifest.
        owned_by_0009 = [
            "ix_package_availability_package_id",
            "ix_package_availability_date",
        ]
        # Revision 0010 owns the single-column indexes on the destination catalog
        # tables plus the packages.destination_id lookup index; like 0006/0009
        # they are deliberately absent from the frozen 0004 manifest.
        owned_by_0010 = [
            "ix_packages_destination_id",
            "ix_destinations_slug",
            "ix_destinations_destination_type",
            "ix_destinations_parent_id",
            "ix_destinations_status",
            "ix_destinations_popularity",
            "ix_destination_translations_locale",
            "ix_destination_aliases_alias",
            "ix_destination_aliases_destination_id",
        ]
        self.assertCountEqual(
            single_column,
            [n for _t, n, _c, _u in mig.MANIFEST] + owned_by_0006 + owned_by_0009 + owned_by_0010,
        )

    def test_owned_by_0003_matches_model_metadata(self):
        metadata = Base.metadata.tables
        for name, table, columns in mig.OWNED_BY_0003:
            with self.subTest(index=name):
                indexes = [i for i in metadata[table].indexes if i.name == name]
                self.assertEqual(len(indexes), 1)
                self.assertEqual(tuple(indexes[0].columns.keys()), tuple(columns))
                self.assertTrue(indexes[0].unique)

    def test_unique_constraints_match_model_metadata(self):
        metadata = Base.metadata.tables
        for name, table, columns in mig.UNIQUE_CONSTRAINTS:
            with self.subTest(constraint=name):
                found = [
                    c for c in metadata[table].constraints
                    if getattr(c, "name", None) == name
                ]
                self.assertEqual(len(found), 1)
                self.assertEqual(tuple(found[0].columns.keys()), tuple(columns))

    def test_revision_does_not_import_application_models(self):
        source = REVISION_PATH.read_text(encoding="utf-8")
        self.assertNotRegex(source, r"^\s*from\s+app\b", re.MULTILINE)
        self.assertNotRegex(source, r"^\s*import\s+app\b", re.MULTILINE)
        self.assertNotIn("from app.models", source)
        self.assertNotIn("Base.metadata", source)


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = full_snapshot()

    def plan(self):
        return mig._build_plan(self.snapshot)

    def assertAborts(self, fragment):
        with self.assertRaises(mig.ReconciliationError) as ctx:
            mig._build_plan(self.snapshot)
        self.assertIn(fragment, str(ctx.exception))

    def test_fully_reconciled_catalog_is_a_noop(self):
        plan = self.plan()
        self.assertEqual(plan["create_indexes"], [])
        self.assertEqual(plan["add_constraints"], [])
        self.assertEqual(plan["adopt_constraints"], [])
        self.assertEqual(len(plan["skipped_indexes"]), 131)
        self.assertEqual(len(plan["skipped_constraints"]), 3)

    def test_exact_match_is_skipped(self):
        plan = self.plan()
        self.assertIn("ix_users_phone_number", plan["skipped_indexes"])
        self.assertNotIn(
            "ix_users_phone_number",
            [name for _t, name, _c, _u, _n in plan["create_indexes"]],
        )

    def test_missing_index_is_created(self):
        del self.snapshot["indexes"]["ix_users_phone_number"]
        plan = self.plan()
        self.assertEqual(
            [e[:4] for e in plan["create_indexes"]],
            [("users", "ix_users_phone_number", "phone_number", False)],
        )

    def test_missing_unique_index_is_created_with_nullability(self):
        del self.snapshot["indexes"]["ix_trip_bookings_booking_code"]
        plan = self.plan()
        entry = [e for e in plan["create_indexes"] if e[1] == "ix_trip_bookings_booking_code"]
        self.assertEqual(len(entry), 1)
        self.assertTrue(entry[0][3])
        self.assertTrue(entry[0][4], "booking_code is nullable and must be marked so")

    def test_conflicting_name_aborts(self):
        self.snapshot["indexes"]["ix_users_phone_number"]["key_columns"] = ["email"]
        self.assertAborts("expected ('phone_number',)")

    def test_conflicting_uniqueness_aborts(self):
        self.snapshot["indexes"]["ix_users_email"]["unique"] = False
        self.assertAborts("expected unique=True")

    def test_equivalent_index_under_unexpected_name_aborts(self):
        del self.snapshot["indexes"]["ix_users_phone_number"]
        self.snapshot["indexes"]["idx_users_phone_number"] = index_entry(
            "users", ["phone_number"], False
        )
        self.assertAborts("equivalent index already exists under an unexpected name")

    def test_invalid_index_aborts(self):
        self.snapshot["indexes"]["ix_users_phone_number"]["valid"] = False
        self.assertAborts("is invalid")

    def test_expression_index_aborts(self):
        self.snapshot["indexes"]["ix_users_phone_number"]["is_expression"] = True
        self.assertAborts("expression index")

    def test_include_columns_abort(self):
        entry = self.snapshot["indexes"]["ix_users_phone_number"]
        entry["include_columns"] = ["email"]
        entry["total_count"] = 2
        self.assertAborts("INCLUDE columns")

    def test_missing_table_aborts(self):
        del self.snapshot["tables"]["users"]
        self.assertAborts("required table 'users' is missing")

    def test_missing_column_aborts(self):
        del self.snapshot["tables"]["users"]["columns"]["phone_number"]
        self.assertAborts("required column 'users.phone_number' is missing")

    def test_missing_primary_key_aborts(self):
        self.snapshot["tables"]["users"]["primary_key"] = ()
        self.assertAborts("required table 'users' has no primary key")

    def test_0003_index_missing_aborts(self):
        del self.snapshot["indexes"]["uq_favorites_user_package"]
        self.assertAborts("owned by revision 0003 is missing")

    def test_0003_index_mismatch_aborts(self):
        self.snapshot["indexes"]["uq_favorites_user_package"]["unique"] = False
        self.assertAborts("uq_favorites_user_package")

    def test_missing_constraint_is_added(self):
        del self.snapshot["constraints"]["uq_offer_comparison_offer"]
        plan = self.plan()
        self.assertEqual(
            [e[:3] for e in plan["add_constraints"]],
            [("uq_offer_comparison_offer", "offer_comparisons", ("trip_offer_id",))],
        )

    def test_constraint_adopted_from_existing_unique_index(self):
        del self.snapshot["constraints"]["uq_offer_comparison_offer"]
        self.snapshot["indexes"]["ix_offer_comparisons_trip_offer_id"] = index_entry(
            "offer_comparisons", ["trip_offer_id"], True
        )
        plan = self.plan()
        self.assertEqual(plan["add_constraints"], [])
        self.assertEqual(
            plan["adopt_constraints"],
            [("uq_offer_comparison_offer", "offer_comparisons", ("trip_offer_id",),
              "ix_offer_comparisons_trip_offer_id")],
        )

    def test_constraint_adoption_rejected_when_index_is_not_unique(self):
        del self.snapshot["constraints"]["uq_offer_comparison_offer"]
        self.snapshot["indexes"]["ix_offer_comparisons_trip_offer_id"] = index_entry(
            "offer_comparisons", ["trip_offer_id"], False
        )
        plan = self.plan()
        self.assertEqual(plan["adopt_constraints"], [])
        self.assertEqual(len(plan["add_constraints"]), 1)

    def test_constraint_adoption_rejected_when_multiple_candidates(self):
        del self.snapshot["constraints"]["uq_offer_comparison_offer"]
        self.snapshot["indexes"]["ix_offer_comparisons_trip_offer_id"] = index_entry(
            "offer_comparisons", ["trip_offer_id"], True
        )
        self.snapshot["indexes"]["idx_offer_comparisons_trip_offer_id"] = index_entry(
            "offer_comparisons", ["trip_offer_id"], True
        )
        self.assertAborts("multiple matching unique indexes exist")

    def test_constraint_name_conflict_aborts(self):
        self.snapshot["constraints"]["uq_offer_comparison_offer"]["key_columns"] = ["trip_request_id"]
        self.assertAborts("exists with a different definition")

    def test_constraint_equivalent_under_unexpected_name_aborts(self):
        del self.snapshot["constraints"]["uq_offer_comparison_offer"]
        self.snapshot["constraints"]["uq_offer_comparison_offer_old"] = {
            "table": "offer_comparisons", "key_columns": ["trip_offer_id"],
        }
        self.assertAborts("equivalent constraint already exists under an unexpected name")


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = full_snapshot()
        self.op = FakeOp()
        self._real_op = mig.op
        mig.op = self.op
        self._real_load = mig._load_snapshot
        mig._load_snapshot = lambda bind: self.snapshot

    def tearDown(self):
        mig.op = self._real_op
        mig._load_snapshot = self._real_load

    def test_lock_timeout_is_set_before_any_ddl(self):
        del self.snapshot["indexes"]["ix_users_phone_number"]
        mig.upgrade()
        self.assertEqual(self.op.statements[0], "SET LOCAL lock_timeout = '5000ms'")

    def test_apply_creates_missing_index_and_constraint(self):
        del self.snapshot["indexes"]["ix_users_phone_number"]
        del self.snapshot["constraints"]["uq_offer_comparison_offer"]
        mig.upgrade()
        self.assertEqual(
            self.op.created, [("ix_users_phone_number", "users", ("phone_number",), False)]
        )
        self.assertIn(
            'ALTER TABLE "offer_comparisons" ADD CONSTRAINT "uq_offer_comparison_offer" '
            'UNIQUE ("trip_offer_id")',
            self.op.statements,
        )

    def test_apply_adopts_existing_unique_index(self):
        del self.snapshot["constraints"]["uq_offer_comparison_offer"]
        self.snapshot["indexes"]["ix_offer_comparisons_trip_offer_id"] = index_entry(
            "offer_comparisons", ["trip_offer_id"], True
        )
        mig.upgrade()
        self.assertIn(
            'ALTER TABLE "offer_comparisons" ADD CONSTRAINT "uq_offer_comparison_offer" '
            'UNIQUE USING INDEX "ix_offer_comparisons_trip_offer_id"',
            self.op.statements,
        )

    def test_unique_indexes_are_guarded_and_nullable_keys_exclude_nulls(self):
        del self.snapshot["indexes"]["ix_trip_bookings_booking_code"]
        del self.snapshot["indexes"]["ix_users_email"]
        mig.upgrade()
        guards = {s for s in self.op.statements if s.startswith("DO $$")}
        self.assertEqual(len(guards), 2)
        booking_guard = [g for g in guards if "booking_code" in g]
        email_guard = [g for g in guards if "users" in g]
        self.assertEqual(len(booking_guard), 1)
        self.assertIn('WHERE "booking_code" IS NOT NULL', booking_guard[0])
        self.assertEqual(len(email_guard), 1)
        self.assertNotIn("IS NOT NULL", email_guard[0])
        for guard in guards:
            self.assertNotIn("attname", guard)
            self.assertIn("COUNT(*)", guard)

    def test_duplicate_guard_never_selects_row_values(self):
        guard = mig._duplicate_guard("trip_bookings", ("booking_code",),
                                     "ix_trip_bookings_booking_code", ("booking_code",))
        self.assertIn("COUNT(*)", guard)
        self.assertIn("HAVING COUNT(*) > 1", guard)
        self.assertNotIn("SELECT booking_code", guard)

    def test_no_ddl_when_preflight_fails(self):
        self.snapshot["indexes"]["ix_users_phone_number"]["key_columns"] = ["email"]
        with self.assertRaises(mig.ReconciliationError):
            mig.upgrade()
        self.assertEqual(self.op.statements, [])
        self.assertEqual(self.op.created, [])

    def test_no_ddl_when_table_is_missing(self):
        del self.snapshot["tables"]["users"]
        with self.assertRaises(mig.ReconciliationError):
            mig.upgrade()
        self.assertEqual(self.op.statements, [])
        self.assertEqual(self.op.created, [])


class GuardTests(unittest.TestCase):
    def test_offline_mode_is_rejected(self):
        op = FakeOp(offline=True)
        real_op = mig.op
        mig.op = op
        real_load = mig._load_snapshot
        mig._load_snapshot = lambda bind: full_snapshot()
        try:
            with self.assertRaises(RuntimeError) as ctx:
                mig.upgrade()
            self.assertIn("--sql", str(ctx.exception))
            self.assertEqual(op.statements, [])
            self.assertEqual(op.created, [])
        finally:
            mig.op = real_op
            mig._load_snapshot = real_load

    def test_downgrade_refuses_to_run(self):
        with self.assertRaises(RuntimeError) as ctx:
            mig.downgrade()
        self.assertIn("Refusing to downgrade", str(ctx.exception))

    def test_revision_is_not_concurrent(self):
        source = REVISION_PATH.read_text(encoding="utf-8")
        self.assertNotIn("CONCURRENTLY", source)


if __name__ == "__main__":
    unittest.main()
