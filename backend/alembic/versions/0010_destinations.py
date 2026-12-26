"""destination catalog: destinations, translations, aliases and the package link

Creates the database foundation for the Sprint 4 destination catalog. The
revision is purely additive: it adds three new tables and one nullable column on
``packages`` and reads or writes no existing row, so a populated database
upgrades without a back-fill and without any application behaviour change.

Upgrade:
  * ``destinations`` - a single self-referential table for Country / Region /
    City. ``destination_type`` says which; ``parent_id`` (nullable, FK ->
    ``destinations.id`` ON DELETE RESTRICT) links a region or city to its
    country. ``status`` is the single visibility source (there is deliberately
    no ``is_hidden`` column). Editorial / pricing / ranking columns:
    ``country_code``, ``hero_image_url``, ``hero_prompt``, ``avg_price``,
    ``currency``, ``popularity``, ``rating``, ``reviews_count``,
    ``is_featured``, ``sort_order`` and the ``created_at`` / ``updated_at``
    timestamps.
  * ``destination_translations`` - one row per ``(destination_id, locale)``.
    ``destination_id`` is a FK -> ``destinations.id`` ON DELETE CASCADE so a
    destination's copy is removed with it. The free-form list columns
    (``highlights``, ``tips``, ``facts``) are JSON-encoded TEXT, mirroring the
    package convention.
  * ``destination_aliases`` - curated lookup aliases; ``alias`` stores a
    normalized string that is globally unique. ``destination_id`` is a FK ->
    ``destinations.id`` ON DELETE CASCADE. Aliases are never derived from
    package text.
  * ``packages.destination_id`` - nullable FK -> ``destinations.id`` ON DELETE
    SET NULL, plus its lookup index. The legacy ``destination`` / ``country`` /
    ``city`` / ``region`` text columns are left exactly as they are, so search
    and every existing package row are unaffected; no back-fill runs here.

Enum columns (``destination_type``, ``status``, ``locale``)
  The models declare these columns as ``Enum(<PyEnum>, native_enum=False)``.
  SQLAlchemy persists the *member names* for such a column (e.g. ``CITY``,
  ``DRAFT``, ``EN``) and, because ``create_constraint`` defaults to ``False``,
  renders a plain ``VARCHAR`` with no CHECK constraint. This revision mirrors
  that faithfully: each enum column is created as
  ``sa.Enum(*NAMES, native_enum=False)`` with the member names spelled out as
  module constants below, so no database-native ENUM type and no CHECK
  constraint are introduced and ``Base.metadata.create_all`` agrees with this
  revision.

Slug uniqueness for root rows
  A plain unique index over ``(parent_id, slug)`` does not constrain root rows:
  SQLite and PostgreSQL both treat NULLs as distinct, so several countries with
  ``parent_id IS NULL`` could share a slug. Two indexes close that hole:
    - ``uq_destinations_parent_slug`` unique ``(parent_id, slug)`` so two
      children of the *same* parent cannot repeat a slug;
    - ``ix_destinations_slug`` a *partial* unique index on ``slug`` restricted to
      ``parent_id IS NULL`` (dialect predicates ``sqlite_where`` /
      ``postgresql_where``) so root slugs stay unique too.

Downgrade
  Removes exactly the objects this revision created - the indexes and tables
  below, the ``packages`` index, the ``packages.destination_id`` foreign key and
  column - and nothing else. The ``packages`` column drop uses Alembic batch
  mode on SQLite (which has no ``DROP COLUMN`` on older engines) and a plain
  ``ALTER TABLE`` on PostgreSQL.

Revision ID: 0010_destinations
Revises: 0009_package_media_availability_services
Create Date: 2026-12-27

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0010_destinations"
down_revision: Union[str, None] = "0009_package_media_availability_services"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


DESTINATIONS_TABLE = "destinations"
TRANSLATIONS_TABLE = "destination_translations"
ALIASES_TABLE = "destination_aliases"
PACKAGES_TABLE = "packages"

# Enum member names persisted by the model columns (see the module docstring).
DESTINATION_TYPE_VALUES = ("COUNTRY", "REGION", "CITY")
DESTINATION_STATUS_VALUES = ("DRAFT", "PUBLISHED", "HIDDEN", "ARCHIVED")
DESTINATION_LOCALE_VALUES = ("EN", "RU", "AZ", "TR")

# Named constraints and foreign keys owned by this revision.
UQ_DESTINATIONS_PARENT_SLUG = "uq_destinations_parent_slug"
UQ_TRANSLATIONS_DESTINATION_LOCALE = "uq_destination_translations_destination_locale"

FK_DESTINATIONS_PARENT = "fk_destinations_parent_id_destinations"
FK_TRANSLATIONS_DESTINATION = "fk_destination_translations_destination_id_destinations"
FK_ALIASES_DESTINATION = "fk_destination_aliases_destination_id_destinations"
FK_PACKAGES_DESTINATION = "fk_packages_destination_id_destinations"

# Named indexes owned by this revision.
IX_DESTINATIONS_SLUG = "ix_destinations_slug"  # partial unique (root rows only)
IX_DESTINATIONS_TYPE = "ix_destinations_destination_type"
IX_DESTINATIONS_PARENT = "ix_destinations_parent_id"
IX_DESTINATIONS_STATUS = "ix_destinations_status"
IX_DESTINATIONS_POPULARITY = "ix_destinations_popularity"
IX_TRANSLATIONS_LOCALE = "ix_destination_translations_locale"
IX_ALIASES_ALIAS = "ix_destination_aliases_alias"  # unique
IX_ALIASES_DESTINATION = "ix_destination_aliases_destination_id"
IX_PACKAGES_DESTINATION = "ix_packages_destination_id"

# Predicate that makes the ``slug`` unique index partial, so it constrains only
# root destinations (where ``parent_id`` is NULL). Expressed per dialect so
# SQLite and PostgreSQL both accept it.
_ROOT_ONLY = sa.text("parent_id IS NULL")


def _enum(values) -> sa.Enum:
    """Enumerate a column exactly as the models do (names, no native type).

    ``nullable`` is deliberately *not* set here: on the models the nullability
    lives on the ``Column``, so it must do so here too. Passing it to the type
    would leave the column itself nullable while the model declares it NOT NULL.
    """
    return sa.Enum(*values, native_enum=False)


def _create_destinations() -> None:
    op.create_table(
        DESTINATIONS_TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column(
            "destination_type", _enum(DESTINATION_TYPE_VALUES), nullable=False
        ),
        sa.Column(
            "parent_id",
            sa.Integer(),
            sa.ForeignKey(
                f"{DESTINATIONS_TABLE}.id",
                name=FK_DESTINATIONS_PARENT,
                ondelete="RESTRICT",
            ),
            nullable=True,
        ),
        sa.Column("status", _enum(DESTINATION_STATUS_VALUES), nullable=False),
        sa.Column("country_code", sa.String(2), nullable=True),
        sa.Column("hero_image_url", sa.Text(), nullable=True),
        sa.Column("hero_prompt", sa.Text(), nullable=True),
        sa.Column("avg_price", sa.Float(), nullable=True),
        sa.Column("currency", sa.String(), nullable=True),
        sa.Column("popularity", sa.Integer(), nullable=False),
        sa.Column("rating", sa.Float(), nullable=True),
        sa.Column("reviews_count", sa.Integer(), nullable=False),
        sa.Column("is_featured", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "parent_id", "slug", name=UQ_DESTINATIONS_PARENT_SLUG
        ),
    )

    op.create_index(
        IX_DESTINATIONS_SLUG,
        DESTINATIONS_TABLE,
        ["slug"],
        unique=True,
        sqlite_where=_ROOT_ONLY,
        postgresql_where=_ROOT_ONLY,
    )
    op.create_index(
        IX_DESTINATIONS_TYPE, DESTINATIONS_TABLE, ["destination_type"], unique=False
    )
    op.create_index(
        IX_DESTINATIONS_PARENT, DESTINATIONS_TABLE, ["parent_id"], unique=False
    )
    op.create_index(IX_DESTINATIONS_STATUS, DESTINATIONS_TABLE, ["status"], unique=False)
    op.create_index(
        IX_DESTINATIONS_POPULARITY, DESTINATIONS_TABLE, ["popularity"], unique=False
    )


def _create_destination_translations() -> None:
    op.create_table(
        TRANSLATIONS_TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "destination_id",
            sa.Integer(),
            sa.ForeignKey(
                f"{DESTINATIONS_TABLE}.id",
                name=FK_TRANSLATIONS_DESTINATION,
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("locale", _enum(DESTINATION_LOCALE_VALUES), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("tagline", sa.String(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("best_season_text", sa.Text(), nullable=True),
        sa.Column("visa_info", sa.Text(), nullable=True),
        sa.Column("weather", sa.Text(), nullable=True),
        sa.Column("highlights", sa.Text(), nullable=True),
        sa.Column("tips", sa.Text(), nullable=True),
        sa.Column("facts", sa.Text(), nullable=True),
        sa.Column("meta_title", sa.String(), nullable=True),
        sa.Column("meta_description", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "destination_id", "locale", name=UQ_TRANSLATIONS_DESTINATION_LOCALE
        ),
    )

    op.create_index(
        IX_TRANSLATIONS_LOCALE, TRANSLATIONS_TABLE, ["locale"], unique=False
    )


def _create_destination_aliases() -> None:
    op.create_table(
        ALIASES_TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "destination_id",
            sa.Integer(),
            sa.ForeignKey(
                f"{DESTINATIONS_TABLE}.id",
                name=FK_ALIASES_DESTINATION,
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("alias", sa.String(), nullable=False),
        sa.Column("locale", _enum(DESTINATION_LOCALE_VALUES), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )

    op.create_index(IX_ALIASES_ALIAS, ALIASES_TABLE, ["alias"], unique=True)
    op.create_index(
        IX_ALIASES_DESTINATION, ALIASES_TABLE, ["destination_id"], unique=False
    )


def _add_packages_destination_link() -> None:
    """Add ``packages.destination_id`` (nullable FK) and its lookup index.

    SQLite cannot add a foreign key to an existing table with ``ALTER TABLE``, so
    the column and constraint are applied through Alembic batch mode (which
    recreates the table). PostgreSQL supports plain ``ALTER TABLE ADD COLUMN``
    followed by ``ADD CONSTRAINT``.
    """
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(PACKAGES_TABLE) as batch_op:
            batch_op.add_column(sa.Column("destination_id", sa.Integer(), nullable=True))
            batch_op.create_foreign_key(
                FK_PACKAGES_DESTINATION,
                DESTINATIONS_TABLE,
                ["destination_id"],
                ["id"],
                ondelete="SET NULL",
            )
    else:
        op.add_column(
            PACKAGES_TABLE, sa.Column("destination_id", sa.Integer(), nullable=True)
        )
        op.create_foreign_key(
            FK_PACKAGES_DESTINATION,
            PACKAGES_TABLE,
            DESTINATIONS_TABLE,
            ["destination_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.create_index(
        IX_PACKAGES_DESTINATION, PACKAGES_TABLE, ["destination_id"], unique=False
    )


def _remove_packages_destination_link() -> None:
    """Drop the ``packages`` index, foreign key and column added above."""
    op.drop_index(IX_PACKAGES_DESTINATION, table_name=PACKAGES_TABLE)

    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(PACKAGES_TABLE) as batch_op:
            batch_op.drop_column("destination_id")
    else:
        op.drop_constraint(FK_PACKAGES_DESTINATION, PACKAGES_TABLE, type_="foreignkey")
        op.drop_column(PACKAGES_TABLE, "destination_id")


def upgrade() -> None:
    _create_destinations()
    _create_destination_translations()
    _create_destination_aliases()
    _add_packages_destination_link()


def downgrade() -> None:
    _remove_packages_destination_link()

    # The alias / translation indexes are dropped with their tables, but drop
    # the indexes explicitly first so the removal is by-name and does not depend
    # on implicit cascade behavior.
    op.drop_index(IX_ALIASES_DESTINATION, table_name=ALIASES_TABLE)
    op.drop_index(IX_ALIASES_ALIAS, table_name=ALIASES_TABLE)
    op.drop_table(ALIASES_TABLE)

    op.drop_index(IX_TRANSLATIONS_LOCALE, table_name=TRANSLATIONS_TABLE)
    op.drop_table(TRANSLATIONS_TABLE)

    op.drop_index(IX_DESTINATIONS_POPULARITY, table_name=DESTINATIONS_TABLE)
    op.drop_index(IX_DESTINATIONS_STATUS, table_name=DESTINATIONS_TABLE)
    op.drop_index(IX_DESTINATIONS_PARENT, table_name=DESTINATIONS_TABLE)
    op.drop_index(IX_DESTINATIONS_TYPE, table_name=DESTINATIONS_TABLE)
    op.drop_index(IX_DESTINATIONS_SLUG, table_name=DESTINATIONS_TABLE)
    op.drop_table(DESTINATIONS_TABLE)
