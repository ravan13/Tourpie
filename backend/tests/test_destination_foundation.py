"""Sprint 4.3 destination foundation tests.

Exercises the destination catalog foundation on three layers, and never touches
a real database and never executes Alembic migration 0009 or 0010:

* Model metadata and relationships for ``Destination``,
  ``DestinationTranslation`` and ``DestinationAlias`` (unbound
  ``Base.metadata`` - no engine).
* Behaviour on a throwaway in-memory SQLite database built from
  ``Base.metadata``: slug / translation / alias uniqueness, the parent-child
  tree, the database-level ``ON DELETE RESTRICT`` / ``ON DELETE SET NULL`` rules
  and the untouched legacy package text columns.
* The *structure* of Alembic revision ``0010_destinations`` - the exact sequence
  of Alembic operations that ``upgrade()`` / ``downgrade()`` request - by driving
  the revision with a recording fake ``op`` that creates no engine, opens no
  connection and emits no SQL. Migration 0010 is therefore never executed
  against any database.

Run with:
    backend/.venv/Scripts/python.exe tests/test_destination_foundation.py
"""

import importlib.util
import re
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sqlalchemy as sa  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.models import (  # noqa: E402
    Base,
    Destination,
    DestinationAlias,
    DestinationLocale,
    DestinationStatus,
    DestinationTranslation,
    DestinationType,
    Package,
)

VERSIONS_DIR = Path(__file__).resolve().parents[1] / "alembic" / "versions"
REVISION_PATH = VERSIONS_DIR / "0010_destinations.py"

_spec = importlib.util.spec_from_file_location("rev_0010_destinations", REVISION_PATH)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


# --- recording Alembic ``op`` (no engine, no connection, no SQL) -------------


class _RecordingBatch:
    """Context-manager stand-in for ``op.batch_alter_table``."""

    def __init__(self, recorder, table):
        self._recorder = recorder
        self._table = table

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def add_column(self, column, **kwargs):
        self._recorder._record(
            "batch.add_column", table=self._table, column=column, kwargs=kwargs
        )

    def create_foreign_key(self, name, referent, local_cols, remote_cols, **kwargs):
        self._recorder._record(
            "batch.create_foreign_key",
            table=self._table,
            name=name,
            referent=referent,
            local_cols=list(local_cols),
            remote_cols=list(remote_cols),
            kwargs=kwargs,
        )

    def drop_column(self, column_name, **kwargs):
        self._recorder._record(
            "batch.drop_column", table=self._table, column=column_name, kwargs=kwargs
        )


class _RecordingOps:
    """Records the Alembic operations a revision requests.

    It performs no DDL, creates no engine and opens no connection, so nothing is
    ever executed against a database.
    """

    def __init__(self, dialect="sqlite"):
        self.operations = []
        self._dialect = dialect

    def _record(self, op_name, **payload):
        self.operations.append({"op": op_name, **payload})

    # -- introspection the revision relies on -------------------------------
    def get_bind(self):
        return types.SimpleNamespace(dialect=types.SimpleNamespace(name=self._dialect))

    # -- direct operations ---------------------------------------------------
    def create_table(self, name, *columns, **kwargs):
        self._record("create_table", name=name, columns=columns, kwargs=kwargs)

    def create_index(self, index_name, table_name, columns, **kwargs):
        self._record(
            "create_index",
            name=index_name,
            table=table_name,
            columns=list(columns),
            kwargs=kwargs,
        )

    def drop_index(self, index_name, table_name=None, **kwargs):
        self._record("drop_index", name=index_name, table=table_name, kwargs=kwargs)

    def drop_table(self, table_name, **kwargs):
        self._record("drop_table", name=table_name, kwargs=kwargs)

    def add_column(self, table_name, column, **kwargs):
        self._record("add_column", table=table_name, column=column, kwargs=kwargs)

    def drop_column(self, table_name, column_name, **kwargs):
        self._record(
            "drop_column", table=table_name, column=column_name, kwargs=kwargs
        )

    def create_foreign_key(
        self, name, source, referent, local_cols, remote_cols, **kwargs
    ):
        self._record(
            "create_foreign_key",
            name=name,
            source=source,
            referent=referent,
            local_cols=list(local_cols),
            remote_cols=list(remote_cols),
            kwargs=kwargs,
        )

    def drop_constraint(self, name, table_name, type_=None, **kwargs):
        self._record(
            "drop_constraint",
            name=name,
            table=table_name,
            constraint_type=type_,
            kwargs=kwargs,
        )

    def batch_alter_table(self, table_name, **kwargs):
        return _RecordingBatch(self, table_name)


def _run(revision_callable, dialect="sqlite"):
    """Invoke ``upgrade``/``downgrade`` with the recording ``op`` installed."""
    recorder = _RecordingOps(dialect)
    original = mig.op
    mig.op = recorder
    try:
        revision_callable()
    finally:
        mig.op = original
    return recorder.operations


def _single(operations, op_name, **match):
    hits = [
        op
        for op in operations
        if op["op"] == op_name and all(op.get(k) == v for k, v in match.items())
    ]
    if len(hits) != 1:
        raise AssertionError(
            "expected exactly one %r matching %s, found %d" % (op_name, match, len(hits))
        )
    return hits[0]


def _table_columns(entry):
    return [c.name for c in entry["columns"] if isinstance(c, sa.Column)]


def _unique_constraints(entry):
    return [c for c in entry["columns"] if isinstance(c, sa.UniqueConstraint)]


def _constraint_columns(constraint):
    """Column names of an unbound constraint declared from string names."""
    pending = getattr(constraint, "_pending_colargs", None)
    if pending:
        return tuple(str(name) for name in pending)
    return tuple(constraint.columns.keys())


def _column(entry, name):
    for column in entry["columns"]:
        if isinstance(column, sa.Column) and column.name == name:
            return column
    raise AssertionError("column %r not found" % name)


# --- revision wiring / chain -------------------------------------------------


class RevisionWiringTests(unittest.TestCase):
    def test_revision_id(self):
        self.assertEqual(mig.revision, "0010_destinations")

    def test_parent_revision_is_0009(self):
        self.assertEqual(
            mig.down_revision, "0009_package_media_availability_services"
        )

    def test_revision_does_not_import_application_models(self):
        source = REVISION_PATH.read_text(encoding="utf-8")
        self.assertNotRegex(source, r"^\s*from\s+app\b", re.MULTILINE)
        self.assertNotRegex(source, r"^\s*import\s+app\b", re.MULTILINE)

    def test_enum_constants_match_the_model_members(self):
        # The migration spells the enum member names out (SQLAlchemy persists the
        # member *names* for ``native_enum=False``); keep them in lock-step with
        # the model enums.
        self.assertEqual(
            mig.DESTINATION_TYPE_VALUES, tuple(m.name for m in DestinationType)
        )
        self.assertEqual(
            mig.DESTINATION_STATUS_VALUES, tuple(m.name for m in DestinationStatus)
        )
        self.assertEqual(
            mig.DESTINATION_LOCALE_VALUES, tuple(m.name for m in DestinationLocale)
        )


class MigrationChainTests(unittest.TestCase):
    """The versions directory must stay a single linear chain with one head."""

    @classmethod
    def setUpClass(cls):
        cls.revisions = {}
        cls.parents = {}
        for path in VERSIONS_DIR.glob("*.py"):
            source = path.read_text(encoding="utf-8")
            rev = re.search(r'^revision:\s*str\s*=\s*"([^"]+)"', source, re.MULTILINE)
            parent = re.search(
                r'^down_revision:\s*Union\[str,\s*None\]\s*=\s*"([^"]+)"',
                source,
                re.MULTILINE,
            )
            if rev is None:
                continue
            cls.revisions[rev.group(1)] = path.name
            cls.parents[rev.group(1)] = parent.group(1) if parent else None

    def test_0010_parents_0009(self):
        self.assertEqual(
            self.parents["0010_destinations"],
            "0009_package_media_availability_services",
        )

    def test_single_head(self):
        parents = set(self.parents.values())
        heads = [rev for rev in self.revisions if rev not in parents]
        self.assertEqual(heads, ["0010_destinations"])

    def test_chain_has_one_root_and_no_dangling_parents(self):
        roots = [rev for rev, parent in self.parents.items() if parent is None]
        self.assertEqual(roots, ["0001_baseline"])
        for parent in set(self.parents.values()):
            if parent is not None:
                self.assertIn(parent, self.revisions)


# --- migration structure (upgrade) -------------------------------------------


class MigrationUpgradeStructureTests(unittest.TestCase):
    def setUp(self):
        self.ops = _run(mig.upgrade)

    def test_creates_the_three_destination_tables_in_order(self):
        created = [op["name"] for op in self.ops if op["op"] == "create_table"]
        self.assertEqual(
            created, ["destinations", "destination_translations", "destination_aliases"]
        )

    def test_destinations_columns_and_nullability(self):
        entry = _single(self.ops, "create_table", name="destinations")
        self.assertEqual(
            _table_columns(entry),
            [
                "id",
                "slug",
                "destination_type",
                "parent_id",
                "status",
                "country_code",
                "hero_image_url",
                "hero_prompt",
                "avg_price",
                "currency",
                "popularity",
                "rating",
                "reviews_count",
                "is_featured",
                "sort_order",
                "created_at",
                "updated_at",
            ],
        )
        # ``status`` is the single visibility source: no ``is_hidden`` column.
        self.assertNotIn("is_hidden", _table_columns(entry))
        for optional in ("parent_id", "country_code", "avg_price", "rating"):
            self.assertTrue(_column(entry, optional).nullable)
        for required in (
            "slug",
            "destination_type",
            "status",
            "popularity",
            "reviews_count",
            "is_featured",
            "sort_order",
            "created_at",
            "updated_at",
        ):
            self.assertFalse(_column(entry, required).nullable)

    def test_destinations_parent_is_a_restricted_self_reference(self):
        entry = _single(self.ops, "create_table", name="destinations")
        parent_fk = next(iter(_column(entry, "parent_id").foreign_keys))
        self.assertEqual(parent_fk.target_fullname, "destinations.id")
        self.assertEqual(parent_fk.ondelete, "RESTRICT")
        self.assertEqual(parent_fk.name, mig.FK_DESTINATIONS_PARENT)

    def test_destinations_unique_constraint_is_named(self):
        entry = _single(self.ops, "create_table", name="destinations")
        constraints = _unique_constraints(entry)
        self.assertEqual(len(constraints), 1)
        self.assertEqual(constraints[0].name, mig.UQ_DESTINATIONS_PARENT_SLUG)
        self.assertEqual(
            _constraint_columns(constraints[0]), ("parent_id", "slug")
        )

    def test_destinations_indexes(self):
        indexes = {
            op["name"]: op for op in self.ops if op["op"] == "create_index"
        }
        self.assertEqual(
            {name for name, op in indexes.items() if op["table"] == "destinations"},
            {
                mig.IX_DESTINATIONS_SLUG,
                mig.IX_DESTINATIONS_TYPE,
                mig.IX_DESTINATIONS_PARENT,
                mig.IX_DESTINATIONS_STATUS,
                mig.IX_DESTINATIONS_POPULARITY,
            },
        )
        slug = indexes[mig.IX_DESTINATIONS_SLUG]
        self.assertTrue(slug["kwargs"]["unique"])
        self.assertEqual(slug["columns"], ["slug"])
        # Root-only partial index, expressed for both dialects.
        self.assertIn("sqlite_where", slug["kwargs"])
        self.assertIn("postgresql_where", slug["kwargs"])
        self.assertEqual(str(slug["kwargs"]["sqlite_where"]), "parent_id IS NULL")
        self.assertEqual(str(slug["kwargs"]["postgresql_where"]), "parent_id IS NULL")
        for name, column in (
            (mig.IX_DESTINATIONS_TYPE, "destination_type"),
            (mig.IX_DESTINATIONS_PARENT, "parent_id"),
            (mig.IX_DESTINATIONS_STATUS, "status"),
            (mig.IX_DESTINATIONS_POPULARITY, "popularity"),
        ):
            self.assertFalse(indexes[name]["kwargs"]["unique"])
            self.assertEqual(indexes[name]["columns"], [column])

    def test_translations_structure(self):
        entry = _single(self.ops, "create_table", name="destination_translations")
        self.assertEqual(
            _table_columns(entry),
            [
                "id",
                "destination_id",
                "locale",
                "name",
                "tagline",
                "description",
                "best_season_text",
                "visa_info",
                "weather",
                "highlights",
                "tips",
                "facts",
                "meta_title",
                "meta_description",
                "created_at",
                "updated_at",
            ],
        )
        fk = next(iter(_column(entry, "destination_id").foreign_keys))
        self.assertEqual(fk.target_fullname, "destinations.id")
        self.assertEqual(fk.ondelete, "CASCADE")
        self.assertEqual(fk.name, mig.FK_TRANSLATIONS_DESTINATION)
        self.assertFalse(_column(entry, "destination_id").nullable)
        constraints = _unique_constraints(entry)
        self.assertEqual(len(constraints), 1)
        self.assertEqual(
            constraints[0].name, mig.UQ_TRANSLATIONS_DESTINATION_LOCALE
        )
        self.assertEqual(
            _constraint_columns(constraints[0]), ("destination_id", "locale")
        )
        locale_index = _single(
            self.ops, "create_index", name=mig.IX_TRANSLATIONS_LOCALE
        )
        self.assertEqual(locale_index["table"], "destination_translations")
        self.assertEqual(locale_index["columns"], ["locale"])
        self.assertFalse(locale_index["kwargs"]["unique"])

    def test_aliases_structure(self):
        entry = _single(self.ops, "create_table", name="destination_aliases")
        self.assertEqual(
            _table_columns(entry), ["id", "destination_id", "alias", "locale", "created_at"]
        )
        fk = next(iter(_column(entry, "destination_id").foreign_keys))
        self.assertEqual(fk.target_fullname, "destinations.id")
        self.assertEqual(fk.ondelete, "CASCADE")
        self.assertEqual(fk.name, mig.FK_ALIASES_DESTINATION)
        self.assertFalse(_column(entry, "destination_id").nullable)
        self.assertTrue(_column(entry, "locale").nullable)
        self.assertEqual(_unique_constraints(entry), [])
        alias_index = _single(self.ops, "create_index", name=mig.IX_ALIASES_ALIAS)
        self.assertEqual(alias_index["columns"], ["alias"])
        self.assertTrue(alias_index["kwargs"]["unique"])
        destination_index = _single(
            self.ops, "create_index", name=mig.IX_ALIASES_DESTINATION
        )
        self.assertEqual(destination_index["columns"], ["destination_id"])
        self.assertFalse(destination_index["kwargs"]["unique"])

    def test_packages_link_sqlite_uses_batch_mode(self):
        ops = _run(mig.upgrade, dialect="sqlite")
        added = _single(ops, "batch.add_column", table="packages")
        self.assertEqual(added["column"].name, "destination_id")
        self.assertTrue(added["column"].nullable)
        self.assertEqual([op["op"] for op in ops if op["op"] == "add_column"], [])
        fk = _single(ops, "batch.create_foreign_key", table="packages")
        self.assertEqual(fk["name"], mig.FK_PACKAGES_DESTINATION)
        self.assertEqual(fk["referent"], "destinations")
        self.assertEqual(fk["local_cols"], ["destination_id"])
        self.assertEqual(fk["remote_cols"], ["id"])
        self.assertEqual(fk["kwargs"]["ondelete"], "SET NULL")
        self.assertEqual(
            [op["op"] for op in ops if op["op"] == "create_foreign_key"], []
        )
        index = _single(ops, "create_index", name=mig.IX_PACKAGES_DESTINATION)
        self.assertEqual(index["table"], "packages")
        self.assertEqual(index["columns"], ["destination_id"])
        self.assertFalse(index["kwargs"]["unique"])

    def test_packages_link_postgres_uses_plain_alter(self):
        ops = _run(mig.upgrade, dialect="postgresql")
        added = _single(ops, "add_column", table="packages")
        self.assertEqual(added["column"].name, "destination_id")
        self.assertTrue(added["column"].nullable)
        self.assertEqual([op["op"] for op in ops if op["op"].startswith("batch.")], [])
        fk = _single(ops, "create_foreign_key", source="packages")
        self.assertEqual(fk["name"], mig.FK_PACKAGES_DESTINATION)
        self.assertEqual(fk["referent"], "destinations")
        self.assertEqual(fk["local_cols"], ["destination_id"])
        self.assertEqual(fk["remote_cols"], ["id"])
        self.assertEqual(fk["kwargs"]["ondelete"], "SET NULL")
        index = _single(ops, "create_index", name=mig.IX_PACKAGES_DESTINATION)
        self.assertEqual(index["table"], "packages")


# --- migration structure (downgrade) -----------------------------------------


class MigrationDowngradeStructureTests(unittest.TestCase):
    def _upgrade_and_downgrade(self, dialect):
        return _run(mig.upgrade, dialect=dialect), _run(mig.downgrade, dialect=dialect)

    def test_sqlite_downgrade_removes_only_what_upgrade_created(self):
        up, down = self._upgrade_and_downgrade("sqlite")
        self.assertEqual(
            {op["name"] for op in down if op["op"] == "drop_table"},
            {op["name"] for op in up if op["op"] == "create_table"},
        )
        self.assertEqual(
            {op["name"] for op in down if op["op"] == "drop_index"},
            {op["name"] for op in up if op["op"] == "create_index"},
        )
        # The packages column is removed through batch mode on SQLite.
        dropped = _single(down, "batch.drop_column", table="packages")
        self.assertEqual(dropped["column"], "destination_id")
        self.assertEqual(
            [op["op"] for op in down if op["op"] == "drop_constraint"], []
        )
        self.assertNotIn("destination_id", [op["column"] for op in down if op["op"] == "drop_column"])

    def test_postgres_downgrade_drops_constraint_then_column(self):
        _up, down = self._upgrade_and_downgrade("postgresql")
        self.assertEqual(
            [op["op"] for op in down if op["op"].startswith("batch.")], []
        )
        constraint = _single(down, "drop_constraint", name=mig.FK_PACKAGES_DESTINATION)
        self.assertEqual(constraint["table"], "packages")
        self.assertEqual(constraint["constraint_type"], "foreignkey")
        column = _single(down, "drop_column", table="packages")
        self.assertEqual(column["column"], "destination_id")

    def test_downgrade_drops_the_named_indexes_and_tables(self):
        _up, down = self._upgrade_and_downgrade("sqlite")
        dropped_indexes = {op["name"] for op in down if op["op"] == "drop_index"}
        self.assertEqual(
            dropped_indexes,
            {
                mig.IX_PACKAGES_DESTINATION,
                mig.IX_ALIASES_DESTINATION,
                mig.IX_ALIASES_ALIAS,
                mig.IX_TRANSLATIONS_LOCALE,
                mig.IX_DESTINATIONS_POPULARITY,
                mig.IX_DESTINATIONS_STATUS,
                mig.IX_DESTINATIONS_PARENT,
                mig.IX_DESTINATIONS_TYPE,
                mig.IX_DESTINATIONS_SLUG,
            },
        )
        self.assertEqual(
            {op["name"] for op in down if op["op"] == "drop_table"},
            {"destination_aliases", "destination_translations", "destinations"},
        )


# --- model metadata ----------------------------------------------------------


class DestinationModelMetadataTests(unittest.TestCase):
    def test_tables_registered(self):
        for name in ("destinations", "destination_translations", "destination_aliases"):
            self.assertIn(name, Base.metadata.tables)

    def test_destinations_columns(self):
        columns = list(Base.metadata.tables["destinations"].columns.keys())
        self.assertEqual(
            columns,
            [
                "id",
                "slug",
                "destination_type",
                "parent_id",
                "status",
                "country_code",
                "hero_image_url",
                "hero_prompt",
                "avg_price",
                "currency",
                "popularity",
                "rating",
                "reviews_count",
                "is_featured",
                "sort_order",
                "created_at",
                "updated_at",
            ],
        )
        self.assertNotIn("is_hidden", columns)

    def test_destinations_indexes(self):
        table = Base.metadata.tables["destinations"]
        indexes = {index.name: index for index in table.indexes}
        self.assertEqual(
            set(indexes),
            {
                "uq_destinations_parent_slug",
                "ix_destinations_slug",
                "ix_destinations_destination_type",
                "ix_destinations_parent_id",
                "ix_destinations_status",
                "ix_destinations_popularity",
            },
        )
        composite = indexes["uq_destinations_parent_slug"]
        self.assertTrue(composite.unique)
        self.assertEqual(tuple(composite.columns.keys()), ("parent_id", "slug"))
        slug = indexes["ix_destinations_slug"]
        self.assertTrue(slug.unique)
        self.assertEqual(tuple(slug.columns.keys()), ("slug",))
        self.assertIsNotNone(slug.dialect_options["sqlite"].get("where"))
        self.assertIsNotNone(slug.dialect_options["postgresql"].get("where"))

    def test_destinations_parent_foreign_key(self):
        column = Base.metadata.tables["destinations"].c["parent_id"]
        self.assertTrue(column.nullable)
        fk = next(iter(column.foreign_keys))
        self.assertEqual(fk.target_fullname, "destinations.id")
        self.assertEqual(fk.ondelete, "RESTRICT")

    def test_translation_metadata(self):
        table = Base.metadata.tables["destination_translations"]
        index_names = {index.name for index in table.indexes}
        self.assertEqual(
            index_names,
            {"uq_destination_translations_destination_locale", "ix_destination_translations_locale"},
        )
        composite = next(
            index
            for index in table.indexes
            if index.name == "uq_destination_translations_destination_locale"
        )
        self.assertTrue(composite.unique)
        self.assertEqual(tuple(composite.columns.keys()), ("destination_id", "locale"))
        fk = next(iter(table.c["destination_id"].foreign_keys))
        self.assertEqual(fk.target_fullname, "destinations.id")
        self.assertEqual(fk.ondelete, "CASCADE")
        self.assertFalse(table.c["destination_id"].nullable)

    def test_alias_metadata(self):
        table = Base.metadata.tables["destination_aliases"]
        indexes = {index.name: index for index in table.indexes}
        self.assertEqual(
            set(indexes), {"ix_destination_aliases_alias", "ix_destination_aliases_destination_id"}
        )
        self.assertTrue(indexes["ix_destination_aliases_alias"].unique)
        self.assertFalse(
            indexes["ix_destination_aliases_destination_id"].unique
        )
        self.assertTrue(table.c["locale"].nullable)
        fk = next(iter(table.c["destination_id"].foreign_keys))
        self.assertEqual(fk.target_fullname, "destinations.id")
        self.assertEqual(fk.ondelete, "CASCADE")

    def test_package_destination_link_metadata(self):
        packages = Base.metadata.tables["packages"]
        column = packages.c["destination_id"]
        self.assertTrue(column.nullable)
        fk = next(iter(column.foreign_keys))
        self.assertEqual(fk.target_fullname, "destinations.id")
        self.assertEqual(fk.ondelete, "SET NULL")
        self.assertIn("ix_packages_destination_id", {i.name for i in packages.indexes})

    def test_legacy_package_text_columns_unchanged(self):
        packages = Base.metadata.tables["packages"]
        for name in ("destination", "country", "city", "region"):
            self.assertIn(name, packages.c)
            self.assertIsInstance(packages.c[name].type, sa.String)
            self.assertTrue(packages.c[name].nullable)


# --- in-memory behaviour -----------------------------------------------------


class _SqliteCase(unittest.TestCase):
    """In-memory SQLite with foreign-key enforcement on for this engine only."""

    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def _enable_foreign_keys(dbapi_connection, _record):  # pragma: no cover
            dbapi_connection.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def make_country(self, slug="turkey", **kwargs):
        destination = Destination(
            slug=slug, destination_type=DestinationType.COUNTRY, **kwargs
        )
        self.session.add(destination)
        return destination


class DestinationSlugUniquenessTests(_SqliteCase):
    def test_root_slug_must_be_unique(self):
        self.make_country("turkey")
        self.session.commit()

        self.session.add(
            Destination(slug="turkey", destination_type=DestinationType.COUNTRY)
        )
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_sibling_slug_must_be_unique_within_one_parent(self):
        country = self.make_country()
        self.session.commit()

        self.session.add(
            Destination(
                slug="istanbul",
                destination_type=DestinationType.CITY,
                parent_id=country.id,
            )
        )
        self.session.commit()

        self.session.add(
            Destination(
                slug="istanbul",
                destination_type=DestinationType.CITY,
                parent_id=country.id,
            )
        )
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_same_slug_is_allowed_under_different_parents(self):
        first = self.make_country("turkey")
        second = self.make_country("georgia")
        self.session.commit()

        self.session.add_all(
            [
                Destination(
                    slug="capital",
                    destination_type=DestinationType.CITY,
                    parent_id=first.id,
                ),
                Destination(
                    slug="capital",
                    destination_type=DestinationType.CITY,
                    parent_id=second.id,
                ),
            ]
        )
        self.session.commit()

        count = (
            self.session.query(Destination)
            .filter(Destination.slug == "capital")
            .count()
        )
        self.assertEqual(count, 2)


class DestinationTranslationUniquenessTests(_SqliteCase):
    def test_locale_must_be_unique_per_destination(self):
        country = self.make_country()
        self.session.commit()

        self.session.add(
            DestinationTranslation(
                destination_id=country.id, locale=DestinationLocale.EN, name="Turkey"
            )
        )
        self.session.commit()

        self.session.add(
            DestinationTranslation(
                destination_id=country.id, locale=DestinationLocale.EN, name="Turkiye"
            )
        )
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

        self.session.add(
            DestinationTranslation(
                destination_id=country.id, locale=DestinationLocale.RU, name="Турция"
            )
        )
        self.session.commit()
        self.assertEqual(
            self.session.query(DestinationTranslation)
            .filter(DestinationTranslation.destination_id == country.id)
            .count(),
            2,
        )


class DestinationAliasUniquenessTests(_SqliteCase):
    def test_alias_is_globally_unique(self):
        first = self.make_country("turkey")
        second = self.make_country("georgia")
        self.session.commit()

        self.session.add(
            DestinationAlias(destination_id=first.id, alias="turkiye")
        )
        self.session.commit()

        self.session.add(
            DestinationAlias(destination_id=second.id, alias="turkiye")
        )
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

        self.session.add(
            DestinationAlias(
                destination_id=second.id, alias="sakartvelo", locale=DestinationLocale.AZ
            )
        )
        self.session.commit()


class DestinationRelationshipTests(_SqliteCase):
    def test_parent_and_children_round_trip(self):
        country = self.make_country()
        self.session.add(country)
        self.session.flush()

        region = Destination(
            slug="marmara",
            destination_type=DestinationType.REGION,
            parent=country,
        )
        self.session.add(region)
        self.session.commit()

        fresh = self.session.get(Destination, region.id)
        self.assertEqual(fresh.parent.slug, "turkey")
        self.assertEqual([child.slug for child in fresh.parent.children], ["marmara"])

    def test_translations_and_aliases_back_populate(self):
        country = self.make_country()
        self.session.add(country)
        self.session.flush()

        self.session.add(
            DestinationTranslation(
                destination_id=country.id, locale=DestinationLocale.EN, name="Turkey"
            )
        )
        self.session.add(DestinationAlias(destination_id=country.id, alias="turkiye"))
        self.session.commit()

        fresh = self.session.get(Destination, country.id)
        self.assertEqual(len(fresh.translations), 1)
        self.assertEqual(len(fresh.aliases), 1)
        self.assertEqual(fresh.translations[0].destination.id, country.id)
        self.assertEqual(fresh.aliases[0].destination.id, country.id)


class DestinationForeignKeyEnforcementTests(_SqliteCase):
    def test_parent_with_children_cannot_be_deleted(self):
        country = self.make_country()
        self.session.add(country)
        self.session.flush()
        self.session.add(
            Destination(
                slug="marmara",
                destination_type=DestinationType.REGION,
                parent_id=country.id,
            )
        )
        self.session.commit()
        country_id = country.id
        self.session.close()

        with self.assertRaises(IntegrityError):
            with self.engine.begin() as conn:
                conn.exec_driver_sql(
                    "DELETE FROM destinations WHERE id = ?", (country_id,)
                )

    def test_deleting_destination_clears_package_link(self):
        destination = self.make_country()
        self.session.add(destination)
        self.session.flush()

        package = Package(
            title="Anatolia Discovery",
            price=1200.0,
            status="active",
            destination="Turkey",
            country="Turkey",
            city="Istanbul",
            region="Marmara",
            destination_id=destination.id,
        )
        self.session.add(package)
        self.session.commit()
        package_id = package.id
        destination_id = destination.id

        self.session.delete(destination)
        self.session.commit()
        self.session.expire_all()

        self.assertIsNone(self.session.get(Package, package_id).destination_id)
        self.assertIsNone(self.session.get(Destination, destination_id))


class PackageCompatibilityTests(_SqliteCase):
    def test_legacy_text_fields_round_trip_without_a_destination_link(self):
        package = Package(
            title="Legacy Package",
            price=500.0,
            status="active",
            destination="Turkey",
            country="Turkey",
            city="Istanbul",
            region="Marmara",
        )
        self.session.add(package)
        self.session.commit()

        fresh = self.session.get(Package, package.id)
        self.assertEqual(fresh.destination, "Turkey")
        self.assertEqual(fresh.country, "Turkey")
        self.assertEqual(fresh.city, "Istanbul")
        self.assertEqual(fresh.region, "Marmara")
        self.assertIsNone(fresh.destination_id)

    def test_destination_link_is_optional_and_assignable(self):
        destination = self.make_country()
        self.session.add(destination)
        self.session.flush()

        package = Package(
            title="Linked Package",
            price=500.0,
            status="active",
            destination="Turkey",
            destination_id=destination.id,
        )
        self.session.add(package)
        self.session.commit()

        fresh = self.session.get(Package, package.id)
        self.assertEqual(fresh.destination_id, destination.id)
        self.assertEqual(fresh.destination, "Turkey")


if __name__ == "__main__":
    unittest.main(verbosity=2)
