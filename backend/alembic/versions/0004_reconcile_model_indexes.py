"""reconcile model index metadata (F13)

Brings a PostgreSQL database that was provisioned before Alembic owned the
index inventory up to the inventory defined by ``app.models``. Databases that
were originally built by the ORM's ``create_all()`` already have most of these
objects; a database built by ``alembic upgrade head`` alone has almost none of
them (revisions 0001/0002 create no indexes, and 0003 creates only five).

Design rules enforced here:

  * The manifest below is frozen and literal. This revision never imports the
    application models, so later model edits can never change what it does.
  * Every preflight check (tables, columns, primary keys, the five indexes owned
    by revision 0003, existing index definitions, constraint ownership) runs
    before a single DDL statement is executed. A failure aborts the revision.
  * Existing indexes are compared by definition, not by name. An object whose
    name matches but whose definition differs, an invalid index, or an
    equivalent index living under an unexpected name aborts the revision
    instead of being silently reused.
  * Indexes and constraints are only created when genuinely missing. Nothing is
    dropped, and no historical or redundant index is removed.
  * The five indexes owned by revision 0003 are verified, never recreated.
  * A named unique constraint may adopt a pre-existing unique index
    (``ALTER TABLE ... ADD CONSTRAINT ... UNIQUE USING INDEX ...``) only after
    exact structural verification.
  * Unique objects are guarded against pre-existing duplicate data. The guard
    reports a count only and never prints row values; nullable keys (for example
    ``trip_bookings.booking_code``) exclude NULLs, which a unique index permits.
  * DDL is ordinary transactional PostgreSQL. Concurrent index builds are
    deliberately not used, so the whole revision either applies or rolls back.
    A bounded ``lock_timeout`` prevents it from queueing behind a long lock.

Non-concurrent index builds briefly block writes on the target table, so this
revision belongs in a maintenance window. ``downgrade()`` refuses to run: the
creation provenance of an index cannot be determined from the catalog, so
dropping the manifest names could remove objects that predate this revision.

Revision ID: 0004_reconcile_model_indexes
Revises: 0003_unique_indexes
Create Date: 2026-11-29

"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision: str = "0004_reconcile_model_indexes"
down_revision: Union[str, None] = "0003_unique_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


class ReconciliationError(RuntimeError):
    """Raised when the catalog does not match the frozen manifest."""


# Bounded wait for locks. DDL that cannot acquire its lock within this window
# aborts the revision and rolls back rather than blocking indefinitely.
LOCK_TIMEOUT_MS = 5000

# Tables that must exist, own a primary key, and provide every referenced
# column. Verified up front so a wrong-schema database aborts before any DDL.
TABLES = (
    "users",
    "user_sessions",
    "agencies",
    "agency_applications",
    "packages",
    "package_status_logs",
    "community_posts",
    "community_comments",
    "community_post_likes",
    "community_post_bookmarks",
    "blog_articles",
    "newsletter_subscribers",
    "moderation_logs",
    "bookings",
    "reviews",
    "agency_availability",
    "agency_team_members",
    "favorites",
    "conversations",
    "messages",
    "notifications",
    "auth_delivery_logs",
    "trip_requests",
    "trip_request_agency_matches",
    "trip_offers",
    "trip_bookings",
    "trip_booking_timeline_events",
    "trip_booking_documents",
    "trip_booking_payments",
    "trip_booking_checklist_items",
    "trip_booking_messages",
    "trip_booking_reviews",
    "trip_offer_messages",
    "trip_offer_notifications",
    "offer_comparisons",
)

# Frozen single-column index manifest: (table, index_name, column, unique).
# Mirrors the SQLAlchemy ``index=True`` / ``unique=True, index=True`` inventory.
MANIFEST = (
    # users
    ("users", "ix_users_email", "email", True),
    ("users", "ix_users_phone_number", "phone_number", False),
    ("users", "ix_users_pending_email", "pending_email", False),
    # user_sessions
    ("user_sessions", "ix_user_sessions_session_id", "session_id", True),
    ("user_sessions", "ix_user_sessions_user_id", "user_id", False),
    ("user_sessions", "ix_user_sessions_created_at", "created_at", False),
    ("user_sessions", "ix_user_sessions_last_seen_at", "last_seen_at", False),
    ("user_sessions", "ix_user_sessions_expires_at", "expires_at", False),
    ("user_sessions", "ix_user_sessions_revoked_at", "revoked_at", False),
    # agencies
    ("agencies", "ix_agencies_name", "name", True),
    ("agencies", "ix_agencies_phone_number", "phone_number", False),
    # packages
    ("packages", "ix_packages_title", "title", False),
    ("packages", "ix_packages_price", "price", False),
    ("packages", "ix_packages_status", "status", False),
    ("packages", "ix_packages_destination", "destination", False),
    ("packages", "ix_packages_country", "country", False),
    ("packages", "ix_packages_city", "city", False),
    ("packages", "ix_packages_region", "region", False),
    ("packages", "ix_packages_package_type", "package_type", False),
    ("packages", "ix_packages_hotel_rating", "hotel_rating", False),
    ("packages", "ix_packages_transportation_type", "transportation_type", False),
    ("packages", "ix_packages_start_date", "start_date", False),
    ("packages", "ix_packages_end_date", "end_date", False),
    ("packages", "ix_packages_archived_at", "archived_at", False),
    ("packages", "ix_packages_category", "category", False),
    ("packages", "ix_packages_agency_id", "agency_id", False),
    ("packages", "ix_packages_created_at", "created_at", False),
    # package_status_logs
    ("package_status_logs", "ix_package_status_logs_package_id", "package_id", False),
    ("package_status_logs", "ix_package_status_logs_changed_by_user_id", "changed_by_user_id", False),
    ("package_status_logs", "ix_package_status_logs_created_at", "created_at", False),
    # community_posts
    ("community_posts", "ix_community_posts_user_id", "user_id", False),
    ("community_posts", "ix_community_posts_tag", "tag", False),
    ("community_posts", "ix_community_posts_status", "status", False),
    # community_comments
    ("community_comments", "ix_community_comments_post_id", "post_id", False),
    ("community_comments", "ix_community_comments_user_id", "user_id", False),
    ("community_comments", "ix_community_comments_status", "status", False),
    # community_post_likes
    ("community_post_likes", "ix_community_post_likes_post_id", "post_id", False),
    ("community_post_likes", "ix_community_post_likes_user_id", "user_id", False),
    # community_post_bookmarks
    ("community_post_bookmarks", "ix_community_post_bookmarks_post_id", "post_id", False),
    ("community_post_bookmarks", "ix_community_post_bookmarks_user_id", "user_id", False),
    # blog_articles
    ("blog_articles", "ix_blog_articles_slug", "slug", True),
    ("blog_articles", "ix_blog_articles_category", "category", False),
    # newsletter_subscribers
    ("newsletter_subscribers", "ix_newsletter_subscribers_email", "email", True),
    # moderation_logs
    ("moderation_logs", "ix_moderation_logs_entity_type", "entity_type", False),
    ("moderation_logs", "ix_moderation_logs_entity_id", "entity_id", False),
    ("moderation_logs", "ix_moderation_logs_user_id", "user_id", False),
    ("moderation_logs", "ix_moderation_logs_reporter_user_id", "reporter_user_id", False),
    # agency_availability
    ("agency_availability", "ix_agency_availability_agency_id", "agency_id", False),
    ("agency_availability", "ix_agency_availability_date", "date", False),
    # agency_team_members
    ("agency_team_members", "ix_agency_team_members_agency_id", "agency_id", False),
    ("agency_team_members", "ix_agency_team_members_email", "email", False),
    # favorites
    ("favorites", "ix_favorites_user_id", "user_id", False),
    ("favorites", "ix_favorites_package_id", "package_id", False),
    # conversations
    ("conversations", "ix_conversations_user_id", "user_id", False),
    ("conversations", "ix_conversations_agency_id", "agency_id", False),
    ("conversations", "ix_conversations_package_id", "package_id", False),
    # messages
    ("messages", "ix_messages_conversation_id", "conversation_id", False),
    ("messages", "ix_messages_sender_user_id", "sender_user_id", False),
    # notifications
    ("notifications", "ix_notifications_user_id", "user_id", False),
    # auth_delivery_logs
    ("auth_delivery_logs", "ix_auth_delivery_logs_user_id", "user_id", False),
    ("auth_delivery_logs", "ix_auth_delivery_logs_channel", "channel", False),
    ("auth_delivery_logs", "ix_auth_delivery_logs_purpose", "purpose", False),
    ("auth_delivery_logs", "ix_auth_delivery_logs_status", "status", False),
    ("auth_delivery_logs", "ix_auth_delivery_logs_created_at", "created_at", False),
    # trip_requests
    ("trip_requests", "ix_trip_requests_request_code", "request_code", True),
    ("trip_requests", "ix_trip_requests_user_id", "user_id", False),
    ("trip_requests", "ix_trip_requests_destination", "destination", False),
    ("trip_requests", "ix_trip_requests_destination_type", "destination_type", False),
    ("trip_requests", "ix_trip_requests_country", "country", False),
    ("trip_requests", "ix_trip_requests_city", "city", False),
    ("trip_requests", "ix_trip_requests_start_date", "start_date", False),
    ("trip_requests", "ix_trip_requests_end_date", "end_date", False),
    ("trip_requests", "ix_trip_requests_expires_at", "expires_at", False),
    ("trip_requests", "ix_trip_requests_status", "status", False),
    ("trip_requests", "ix_trip_requests_archived_at", "archived_at", False),
    ("trip_requests", "ix_trip_requests_created_at", "created_at", False),
    # trip_request_agency_matches
    ("trip_request_agency_matches", "ix_trip_request_agency_matches_trip_request_id", "trip_request_id", False),
    ("trip_request_agency_matches", "ix_trip_request_agency_matches_agency_id", "agency_id", False),
    ("trip_request_agency_matches", "ix_trip_request_agency_matches_status", "status", False),
    ("trip_request_agency_matches", "ix_trip_request_agency_matches_created_at", "created_at", False),
    # trip_offers
    ("trip_offers", "ix_trip_offers_trip_request_id", "trip_request_id", False),
    ("trip_offers", "ix_trip_offers_agency_id", "agency_id", False),
    ("trip_offers", "ix_trip_offers_created_by_user_id", "created_by_user_id", False),
    ("trip_offers", "ix_trip_offers_expires_at", "expires_at", False),
    ("trip_offers", "ix_trip_offers_status", "status", False),
    ("trip_offers", "ix_trip_offers_created_at", "created_at", False),
    # trip_bookings
    ("trip_bookings", "ix_trip_bookings_booking_code", "booking_code", True),
    ("trip_bookings", "ix_trip_bookings_trip_request_id", "trip_request_id", False),
    ("trip_bookings", "ix_trip_bookings_trip_offer_id", "trip_offer_id", True),
    ("trip_bookings", "ix_trip_bookings_user_id", "user_id", False),
    ("trip_bookings", "ix_trip_bookings_agency_id", "agency_id", False),
    ("trip_bookings", "ix_trip_bookings_status", "status", False),
    ("trip_bookings", "ix_trip_bookings_created_at", "created_at", False),
    # trip_booking_timeline_events
    ("trip_booking_timeline_events", "ix_trip_booking_timeline_events_booking_id", "booking_id", False),
    ("trip_booking_timeline_events", "ix_trip_booking_timeline_events_event_type", "event_type", False),
    ("trip_booking_timeline_events", "ix_trip_booking_timeline_events_actor_user_id", "actor_user_id", False),
    ("trip_booking_timeline_events", "ix_trip_booking_timeline_events_created_at", "created_at", False),
    # trip_booking_documents
    ("trip_booking_documents", "ix_trip_booking_documents_booking_id", "booking_id", False),
    ("trip_booking_documents", "ix_trip_booking_documents_uploader_user_id", "uploader_user_id", False),
    ("trip_booking_documents", "ix_trip_booking_documents_document_type", "document_type", False),
    ("trip_booking_documents", "ix_trip_booking_documents_status", "status", False),
    ("trip_booking_documents", "ix_trip_booking_documents_created_at", "created_at", False),
    # trip_booking_payments
    ("trip_booking_payments", "ix_trip_booking_payments_booking_id", "booking_id", False),
    ("trip_booking_payments", "ix_trip_booking_payments_status", "status", False),
    ("trip_booking_payments", "ix_trip_booking_payments_reference_number", "reference_number", False),
    ("trip_booking_payments", "ix_trip_booking_payments_created_at", "created_at", False),
    # trip_booking_checklist_items
    ("trip_booking_checklist_items", "ix_trip_booking_checklist_items_booking_id", "booking_id", False),
    ("trip_booking_checklist_items", "ix_trip_booking_checklist_items_is_completed", "is_completed", False),
    ("trip_booking_checklist_items", "ix_trip_booking_checklist_items_created_at", "created_at", False),
    # trip_booking_messages
    ("trip_booking_messages", "ix_trip_booking_messages_booking_id", "booking_id", False),
    ("trip_booking_messages", "ix_trip_booking_messages_sender_user_id", "sender_user_id", False),
    ("trip_booking_messages", "ix_trip_booking_messages_created_at", "created_at", False),
    # trip_booking_reviews
    ("trip_booking_reviews", "ix_trip_booking_reviews_booking_id", "booking_id", True),
    ("trip_booking_reviews", "ix_trip_booking_reviews_trip_request_id", "trip_request_id", False),
    ("trip_booking_reviews", "ix_trip_booking_reviews_user_id", "user_id", False),
    ("trip_booking_reviews", "ix_trip_booking_reviews_agency_id", "agency_id", False),
    ("trip_booking_reviews", "ix_trip_booking_reviews_created_at", "created_at", False),
    # trip_offer_messages
    ("trip_offer_messages", "ix_trip_offer_messages_trip_request_id", "trip_request_id", False),
    ("trip_offer_messages", "ix_trip_offer_messages_trip_offer_id", "trip_offer_id", False),
    ("trip_offer_messages", "ix_trip_offer_messages_user_id", "user_id", False),
    ("trip_offer_messages", "ix_trip_offer_messages_agency_id", "agency_id", False),
    ("trip_offer_messages", "ix_trip_offer_messages_sender_user_id", "sender_user_id", False),
    ("trip_offer_messages", "ix_trip_offer_messages_created_at", "created_at", False),
    # trip_offer_notifications
    ("trip_offer_notifications", "ix_trip_offer_notifications_recipient_user_id", "recipient_user_id", False),
    ("trip_offer_notifications", "ix_trip_offer_notifications_trip_request_id", "trip_request_id", False),
    ("trip_offer_notifications", "ix_trip_offer_notifications_trip_offer_id", "trip_offer_id", False),
    ("trip_offer_notifications", "ix_trip_offer_notifications_type", "type", False),
    ("trip_offer_notifications", "ix_trip_offer_notifications_created_at", "created_at", False),
    # offer_comparisons
    ("offer_comparisons", "ix_offer_comparisons_trip_request_id", "trip_request_id", False),
    ("offer_comparisons", "ix_offer_comparisons_budget_status", "budget_status", False),
    ("offer_comparisons", "ix_offer_comparisons_created_at", "created_at", False),
)

# Composite unique indexes owned by revision 0003. Verified, never recreated.
OWNED_BY_0003 = (
    ("uq_community_post_likes_post_user", "community_post_likes", ("post_id", "user_id")),
    ("uq_community_post_bookmarks_post_user", "community_post_bookmarks", ("post_id", "user_id")),
    ("uq_favorites_user_package", "favorites", ("user_id", "package_id")),
    ("uq_agency_availability_agency_date", "agency_availability", ("agency_id", "date")),
    ("uq_agency_team_members_agency_email", "agency_team_members", ("agency_id", "email")),
)

# Named unique constraints that no migration created. Added when absent; an
# exactly matching pre-existing unique index may be adopted instead.
UNIQUE_CONSTRAINTS = (
    ("uq_trip_request_agency_match", "trip_request_agency_matches", ("trip_request_id", "agency_id")),
    ("uq_trip_offer_request_agency", "trip_offers", ("trip_request_id", "agency_id")),
    ("uq_offer_comparison_offer", "offer_comparisons", ("trip_offer_id",)),
)

MANIFEST_INDEX_NAMES = frozenset(name for _table, name, _column, _unique in MANIFEST)


_TABLE_COLUMNS_SQL = text(
    """
    SELECT c.relname AS table_name,
           a.attname AS column_name,
           a.attnotnull AS not_null
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_attribute a ON a.attrelid = c.oid
    WHERE n.nspname = current_schema()
      AND c.relkind = 'r'
      AND a.attnum > 0
      AND NOT a.attisdropped
    """
)

_PRIMARY_KEY_SQL = text(
    """
    SELECT c.relname AS table_name,
           a.attname AS column_name
    FROM pg_index ix
    JOIN pg_class c ON c.oid = ix.indrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(ix.indkey::int2[])
    WHERE n.nspname = current_schema()
      AND c.relkind = 'r'
      AND ix.indisprimary
    """
)

# indnkeyatts is the number of leading key columns; any trailing positions are
# INCLUDE columns and must not take part in key-column comparisons.
_INDEX_META_SQL = text(
    """
    SELECT i.relname AS index_name,
           c.relname AS table_name,
           ix.indisunique AS is_unique,
           ix.indisvalid AS is_valid,
           ix.indisprimary AS is_primary,
           ix.indnkeyatts AS key_count,
           ix.indnatts AS total_count,
           am.amname AS method,
           (ix.indexprs IS NOT NULL) AS is_expression,
           (ix.indpred IS NOT NULL) AS is_partial
    FROM pg_index ix
    JOIN pg_class i ON i.oid = ix.indexrelid
    JOIN pg_class c ON c.oid = ix.indrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_am am ON am.oid = i.relam
    WHERE n.nspname = current_schema()
      AND c.relkind = 'r'
    """
)

_INDEX_COLUMNS_SQL = text(
    """
    SELECT i.relname AS index_name,
           a.attname AS column_name,
           keys.ordinality AS position
    FROM pg_index ix
    JOIN pg_class i ON i.oid = ix.indexrelid
    JOIN pg_class c ON c.oid = ix.indrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN LATERAL unnest(ix.indkey::int2[]) WITH ORDINALITY AS keys(attnum, ordinality) ON TRUE
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = keys.attnum
    WHERE n.nspname = current_schema()
      AND c.relkind = 'r'
    ORDER BY i.relname, keys.ordinality
    """
)

_CONSTRAINT_SQL = text(
    """
    SELECT con.conname AS constraint_name,
           c.relname AS table_name,
           keys.ordinality AS position,
           a.attname AS column_name
    FROM pg_constraint con
    JOIN pg_class c ON c.oid = con.conrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS keys(attnum, ordinality) ON TRUE
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = keys.attnum
    WHERE n.nspname = current_schema()
      AND c.relkind = 'r'
      AND con.contype = 'u'
    ORDER BY con.conname, keys.ordinality
    """
)


def _load_snapshot(bind) -> dict:
    """Read the current catalog into a plain, comparable structure.

    Only read-only catalog queries run here; no DDL is ever issued.
    """
    tables: dict = {}
    for row in bind.execute(_TABLE_COLUMNS_SQL).mappings():
        entry = tables.setdefault(
            row["table_name"], {"columns": {}, "primary_key": ()}
        )
        entry["columns"][row["column_name"]] = bool(row["not_null"])

    for row in bind.execute(_PRIMARY_KEY_SQL).mappings():
        entry = tables.setdefault(
            row["table_name"], {"columns": {}, "primary_key": ()}
        )
        entry["primary_key"] = tuple(entry["primary_key"]) + (row["column_name"],)

    index_meta: dict = {}
    for row in bind.execute(_INDEX_META_SQL).mappings():
        if row["table_name"] not in TABLES:
            continue
        index_meta[row["index_name"]] = {
            "table": row["table_name"],
            "unique": bool(row["is_unique"]),
            "valid": bool(row["is_valid"]),
            "primary": bool(row["is_primary"]),
            "key_count": int(row["key_count"]),
            "total_count": int(row["total_count"]),
            "method": row["method"],
            "is_expression": bool(row["is_expression"]),
            "is_partial": bool(row["is_partial"]),
            "key_columns": [],
            "include_columns": [],
        }

    for row in bind.execute(_INDEX_COLUMNS_SQL).mappings():
        meta = index_meta.get(row["index_name"])
        if meta is None:
            continue
        position = int(row["position"])
        if position <= meta["key_count"]:
            meta["key_columns"].append(row["column_name"])
        else:
            meta["include_columns"].append(row["column_name"])

    constraints: dict = {}
    for row in bind.execute(_CONSTRAINT_SQL).mappings():
        if row["table_name"] not in TABLES:
            continue
        entry = constraints.setdefault(
            row["constraint_name"], {"table": row["table_name"], "key_columns": []}
        )
        entry["key_columns"].append(row["column_name"])

    return {"tables": tables, "indexes": index_meta, "constraints": constraints}


def _index_problems(name, table, columns, unique, existing) -> list:
    """Return every way an existing index fails to match its expected definition."""
    problems = []
    if existing["table"] != table:
        problems.append(f"index '{name}' is defined on table '{existing['table']}', expected '{table}'")
    if not existing["valid"]:
        problems.append(f"index '{name}' is invalid and must be repaired before this revision can run")
    if existing["primary"]:
        problems.append(f"index '{name}' backs a primary key and cannot be reconciled")
    if existing["method"] != "btree":
        problems.append(f"index '{name}' uses method '{existing['method']}', expected 'btree'")
    if existing["is_expression"]:
        problems.append(f"index '{name}' is an expression index and cannot be reconciled")
    if existing["is_partial"]:
        problems.append(f"index '{name}' is a partial index and cannot be reconciled")
    if existing["include_columns"]:
        problems.append(f"index '{name}' carries INCLUDE columns and cannot be reconciled")
    if tuple(existing["key_columns"]) != tuple(columns):
        problems.append(
            f"index '{name}' is defined on {tuple(existing['key_columns'])}, expected {tuple(columns)}"
        )
    if bool(existing["unique"]) != bool(unique):
        problems.append(
            f"index '{name}' has unique={bool(existing['unique'])}, expected unique={bool(unique)}"
        )
    return problems


def _build_plan(snapshot: dict) -> dict:
    """Compare the catalog snapshot against the manifest without issuing DDL.

    Returns the work to perform, or raises ``ReconciliationError`` describing
    every problem found. Nothing is executed by this function.
    """
    tables = snapshot["tables"]
    indexes = snapshot["indexes"]
    constraints = snapshot["constraints"]
    problems: list = []

    for table in TABLES:
        info = tables.get(table)
        if info is None:
            problems.append(f"required table '{table}' is missing")
        elif not info.get("primary_key"):
            problems.append(f"required table '{table}' has no primary key")

    expected_columns = list(
        (table, column) for table, _name, column, _unique in MANIFEST
    )
    expected_columns += [(table, column) for _n, table, cols in OWNED_BY_0003 for column in cols]
    expected_columns += [(table, column) for _n, table, cols in UNIQUE_CONSTRAINTS for column in cols]
    for table, column in expected_columns:
        info = tables.get(table)
        if info is not None and column not in info["columns"]:
            problems.append(f"required column '{table}.{column}' is missing")

    create_indexes: list = []
    skipped_indexes: list = []
    for table, name, column, unique in MANIFEST:
        existing = indexes.get(name)
        if existing is not None:
            problems.extend(_index_problems(name, table, (column,), unique, existing))
            skipped_indexes.append(name)
            continue
        equivalent = [
            other_name
            for other_name, other in indexes.items()
            if other_name != name
            and other["table"] == table
            and tuple(other["key_columns"]) == (column,)
            and bool(other["unique"]) == bool(unique)
        ]
        if equivalent:
            problems.append(
                f"index '{name}' is missing but an equivalent index already exists under an "
                f"unexpected name ({', '.join(sorted(equivalent))}) on {table}({column})"
            )
            continue
        info = tables.get(table)
        nullable = True if info is None else not bool(info["columns"].get(column, True))
        create_indexes.append((table, name, column, unique, nullable))

    for name, table, columns in OWNED_BY_0003:
        existing = indexes.get(name)
        if existing is None:
            problems.append(
                f"index '{name}' owned by revision 0003 is missing; refusing to recreate it"
            )
        else:
            problems.extend(_index_problems(name, table, columns, True, existing))

    add_constraints: list = []
    adopt_constraints: list = []
    skipped_constraints: list = []
    for name, table, columns in UNIQUE_CONSTRAINTS:
        columns = tuple(columns)
        existing = constraints.get(name)
        if existing is not None:
            if existing["table"] != table or tuple(existing["key_columns"]) != columns:
                problems.append(
                    f"constraint '{name}' exists with a different definition "
                    f"({existing['table']}, {tuple(existing['key_columns'])})"
                )
            else:
                skipped_constraints.append(name)
            continue

        same_definition = [
            other_name
            for other_name, other in constraints.items()
            if other_name != name
            and other["table"] == table
            and tuple(other["key_columns"]) == columns
        ]
        if same_definition:
            problems.append(
                f"constraint '{name}' is missing but an equivalent constraint already exists "
                f"under an unexpected name ({', '.join(sorted(same_definition))})"
            )
            continue

        candidates = [
            index_name
            for index_name, index in indexes.items()
            if index["table"] == table
            and tuple(index["key_columns"]) == columns
            and index["unique"]
            and index["valid"]
            and index["method"] == "btree"
            and not index["is_expression"]
            and not index["is_partial"]
            and not index["primary"]
            and not index["include_columns"]
        ]
        if len(candidates) > 1:
            problems.append(
                f"constraint '{name}' cannot be adopted: multiple matching unique indexes exist "
                f"({', '.join(sorted(candidates))})"
            )
        elif len(candidates) == 1:
            if candidates[0] in MANIFEST_INDEX_NAMES:
                problems.append(
                    f"constraint '{name}' would adopt index '{candidates[0]}', which this "
                    f"revision owns; refusing to rename it"
                )
            else:
                adopt_constraints.append((name, table, columns, candidates[0]))
        else:
            info = tables.get(table)
            nullables = tuple(
                column
                for column in columns
                if info is None or not bool(info["columns"].get(column, True))
            )
            add_constraints.append((name, table, columns, nullables))

    if problems:
        raise ReconciliationError(
            "0004_reconcile_model_indexes preflight failed; no DDL was executed:\n  - "
            + "\n  - ".join(problems)
        )

    return {
        "create_indexes": create_indexes,
        "add_constraints": add_constraints,
        "adopt_constraints": adopt_constraints,
        "skipped_indexes": skipped_indexes,
        "skipped_constraints": skipped_constraints,
    }


def _duplicate_guard(table, columns, object_name, nullable_columns) -> str:
    """Static SQL that aborts when duplicate key groups exist.

    Reports a count only; row values are never read or printed. Nullable keys are
    excluded because a unique index permits multiple NULLs.
    """
    quoted_columns = ", ".join('"%s"' % column for column in columns)
    where = ""
    if nullable_columns:
        where = " WHERE " + " AND ".join(
            '"%s" IS NOT NULL' % column for column in nullable_columns
        )
    label = ", ".join(columns)
    return (
        "DO $$\n"
        "DECLARE offenders bigint;\n"
        "BEGIN\n"
        "    SELECT COUNT(*) INTO offenders FROM (\n"
        f'        SELECT 1 FROM "{table}"{where} GROUP BY {quoted_columns} HAVING COUNT(*) > 1\n'
        "    ) dup;\n"
        "    IF offenders > 0 THEN\n"
        f"        RAISE EXCEPTION 'Cannot create unique object {object_name}: % duplicate group(s) on {table}({label})', offenders;\n"
        "    END IF;\n"
        "END $$;"
    )


def _apply(plan: dict) -> None:
    """Execute the planned DDL. Runs only after a clean preflight."""
    op.execute("SET LOCAL lock_timeout = '%sms'" % LOCK_TIMEOUT_MS)

    for table, name, column, unique, nullable in plan["create_indexes"]:
        if unique:
            op.execute(
                _duplicate_guard(table, (column,), name, (column,) if nullable else ())
            )
        op.create_index(name, table, [column], unique=unique)

    for name, table, columns, nullables in plan["add_constraints"]:
        op.execute(_duplicate_guard(table, columns, name, nullables))
        quoted = ", ".join('"%s"' % column for column in columns)
        op.execute(f'ALTER TABLE "{table}" ADD CONSTRAINT "{name}" UNIQUE ({quoted})')

    for name, table, columns, index_name in plan["adopt_constraints"]:
        op.execute(
            f'ALTER TABLE "{table}" ADD CONSTRAINT "{name}" UNIQUE USING INDEX "{index_name}"'
        )


def upgrade() -> None:
    context = op.get_context()
    if context.is_offline_mode():
        raise RuntimeError(
            "0004_reconcile_model_indexes needs the live catalog to compare existing index "
            "definitions; it cannot be rendered with 'alembic upgrade --sql'."
        )

    snapshot = _load_snapshot(op.get_bind())
    plan = _build_plan(snapshot)
    _apply(plan)


def downgrade() -> None:
    raise RuntimeError(
        "Refusing to downgrade 0004_reconcile_model_indexes. The creation provenance of these "
        "indexes cannot be determined from the catalog, so dropping them could remove objects "
        "that predate this revision. Roll back by restoring a backup or by removing the "
        "specific indexes manually once you have confirmed they were created here."
    )
