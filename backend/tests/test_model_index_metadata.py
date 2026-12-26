"""Check the approved index inventory on unbound SQLAlchemy metadata."""

import unittest

from sqlalchemy import UniqueConstraint

from app.models import Base


# Each token denotes ix_<table>_<column>; a trailing * denotes a unique index.
# The inventory is the frozen 0004 manifest plus the single-column indexes owned
# by revision 0006 (users.agency_id; bookings/reviews.user_id and package_id).
SINGLE_COLUMNS = {
    "users": "email* phone_number pending_email agency_id",
    "user_sessions": "session_id* user_id created_at last_seen_at expires_at revoked_at",
    "agencies": "name* phone_number",
    "agency_applications": "",
    "packages": "title price status destination country city region package_type hotel_rating "
                "transportation_type start_date end_date archived_at category agency_id destination_id created_at",
    "package_availability": "package_id date",
    "package_status_logs": "package_id changed_by_user_id created_at",
    "community_posts": "user_id tag status",
    "community_comments": "post_id user_id status",
    "community_post_likes": "post_id user_id",
    "community_post_bookmarks": "post_id user_id",
    "blog_articles": "slug* category",
    "newsletter_subscribers": "email*",
    "moderation_logs": "entity_type entity_id user_id reporter_user_id",
    "bookings": "user_id package_id",
    "reviews": "user_id package_id",
    "agency_availability": "agency_id date",
    "agency_team_members": "agency_id email",
    "favorites": "user_id package_id",
    "conversations": "user_id agency_id package_id",
    "messages": "conversation_id sender_user_id",
    "notifications": "user_id",
    "auth_delivery_logs": "user_id channel purpose status created_at",
    "trip_requests": "request_code* user_id destination destination_type country city start_date "
                     "end_date expires_at status archived_at created_at",
    "trip_request_agency_matches": "trip_request_id agency_id status created_at",
    "trip_offers": "trip_request_id agency_id created_by_user_id expires_at status created_at",
    "trip_bookings": "booking_code* trip_request_id trip_offer_id* user_id agency_id status created_at",
    "trip_booking_timeline_events": "booking_id event_type actor_user_id created_at",
    "trip_booking_documents": "booking_id uploader_user_id document_type status created_at",
    "trip_booking_payments": "booking_id status reference_number created_at",
    "trip_booking_checklist_items": "booking_id is_completed created_at",
    "trip_booking_messages": "booking_id sender_user_id created_at",
    "trip_booking_reviews": "booking_id* trip_request_id user_id agency_id created_at",
    "trip_offer_messages": "trip_request_id trip_offer_id user_id agency_id sender_user_id created_at",
    "trip_offer_notifications": "recipient_user_id trip_request_id trip_offer_id type created_at",
    "offer_comparisons": "trip_request_id budget_status created_at",
    "destinations": "slug* destination_type parent_id status popularity",
    "destination_translations": "locale",
    "destination_aliases": "destination_id alias*",
}


class ModelIndexMetadataTests(unittest.TestCase):
    def test_primary_keys_without_secondary_id_indexes(self):
        tables = Base.metadata.tables
        self.assertEqual(set(tables), set(SINGLE_COLUMNS))
        self.assertEqual(len(tables), 39)
        for name, table in tables.items():
            with self.subTest(table=name):
                self.assertEqual(tuple(table.primary_key.columns.keys()), ("id",))
                self.assertTrue(table.c.id.primary_key)
                self.assertFalse(table.c.id.index)
                self.assertNotIn(f"ix_{name}_id", [i.name for i in table.indexes])

    def test_retained_single_column_indexes(self):
        for name, tokens in SINGLE_COLUMNS.items():
            with self.subTest(table=name):
                expected = []
                for token in tokens.split():
                    column = token.rstrip("*")
                    expected.append((f"ix_{name}_{column}", column, token.endswith("*")))
                actual = [(i.name, i.expressions[0].name, i.unique)
                          for i in Base.metadata.tables[name].indexes if len(i.expressions) == 1]
                self.assertCountEqual(actual, expected)

    def test_composite_indexes_match_owned_revisions(self):
        # Revisions 0003 (five community/favorites/agency uniques), 0008
        # (uq_reviews_user_package), 0009 (uq_package_availability_package_date)
        # and 0010 (the destination parent/slug and translation locale uniques)
        # own every composite index in the model.
        actual = [(t.name, i.name, tuple(i.columns.keys()), i.unique)
                  for t in Base.metadata.tables.values() for i in t.indexes if len(i.expressions) > 1]
        self.assertCountEqual(actual, [
            ("community_post_likes", "uq_community_post_likes_post_user", ("post_id", "user_id"), True),
            ("community_post_bookmarks", "uq_community_post_bookmarks_post_user", ("post_id", "user_id"), True),
            ("favorites", "uq_favorites_user_package", ("user_id", "package_id"), True),
            ("agency_availability", "uq_agency_availability_agency_date", ("agency_id", "date"), True),
            ("agency_team_members", "uq_agency_team_members_agency_email", ("agency_id", "email"), True),
            ("reviews", "uq_reviews_user_package", ("user_id", "package_id"), True),
            ("package_availability", "uq_package_availability_package_date", ("package_id", "date"), True),
            ("destinations", "uq_destinations_parent_slug", ("parent_id", "slug"), True),
            ("destination_translations", "uq_destination_translations_destination_locale", ("destination_id", "locale"), True),
        ])

    def test_named_unique_constraints(self):
        actual = [(t.name, c.name, tuple(c.columns.keys())) for t in Base.metadata.tables.values()
                  for c in t.constraints if isinstance(c, UniqueConstraint)]
        self.assertCountEqual(actual, [
            ("trip_request_agency_matches", "uq_trip_request_agency_match", ("trip_request_id", "agency_id")),
            ("trip_offers", "uq_trip_offer_request_agency", ("trip_request_id", "agency_id")),
            ("offer_comparisons", "uq_offer_comparison_offer", ("trip_offer_id",)),
        ])

    def test_offer_comparison_keeps_required_foreign_key_without_extra_index(self):
        table = Base.metadata.tables["offer_comparisons"]
        self.assertFalse(table.c.trip_offer_id.nullable)
        self.assertEqual({fk.target_fullname for fk in table.c.trip_offer_id.foreign_keys}, {"trip_offers.id"})
        self.assertFalse(any(tuple(i.columns.keys()) == ("trip_offer_id",) for i in table.indexes))
