"""Focused tests for batched trip-booking summary enrichment.

``_enrich_many_bookings`` (used by ``list_my_trip_bookings`` and
``admin_list_trip_bookings``) replaces the previous per-booking enrichment with a
constant number of batched queries. These tests verify that:

  * multiple bookings are enriched correctly from a single set of batched queries,
  * the field values match the previous per-booking implementation,
  * the query count does not grow with the number of bookings,
  * empty result sets issue no enrichment queries and do not raise,
  * missing optional relationships (an absent review, zero child rows) are handled,
  * the single-booking ``_enrich_booking_summary`` path still works for the other
    endpoints that call it,
  * the list endpoints keep their authorization, ordering and commit behaviour.

No database is used: ``db`` is a scripted fake and the router is imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_trip_booking_enrichment.py
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from app import models  # noqa: E402
from app.routers import trip_marketplace as tm  # noqa: E402


class FakeResult:
    def __init__(self, result):
        self._result = result

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def group_by(self, *args, **kwargs):
        return self

    def all(self):
        return self._result

    def first(self):
        return self._result[0] if self._result else None

    def scalar(self):
        return self._result


class FakeDb:
    """Scripted session that counts ``query()`` calls.

    Results are returned in the order the queries are issued (the same queue
    convention used elsewhere in this test suite). An exhausted queue yields an
    empty result set.
    """

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0
        self.commit_calls = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        return FakeResult(self._results.pop(0) if self._results else [])

    def commit(self):
        self.commit_calls += 1


def make_request(rid=101, **overrides):
    data = {
        "id": rid,
        "request_code": f"TR-{rid}",
        "destination": "Kyoto",
        "start_date": "2026-03-01",
        "end_date": "2026-03-08",
        "duration": 7,
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


def make_offer(oid=201, **overrides):
    data = {"id": oid, "price": 1500.0, "total_price": 1600.0, "currency": "usd", "hotel": "Ritz"}
    data.update(overrides)
    return types.SimpleNamespace(**data)


def make_agency(aid=301, **overrides):
    data = {"id": aid, "name": "Sky Travel", "rating": 4.5, "reviews_count": 12}
    data.update(overrides)
    return types.SimpleNamespace(**data)


def make_booking(bid, request_id=101, offer_id=201, agency_id=301, **overrides):
    data = {
        "id": bid,
        "trip_request_id": request_id,
        "trip_offer_id": offer_id,
        "agency_id": agency_id,
        "booking_code": f"TP-{bid}",
        "status": "confirmed",
        "created_at": None,
        # Pre-existing values; enrichment either overwrites or leaves these alone.
        "request_code": None,
        "destination": None,
        "start_date": None,
        "end_date": None,
        "duration": None,
        "agency_name": None,
        "agency_rating": None,
        "agency_reviews_count": None,
        "total_price": None,
        "currency": None,
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


def enrichment_results(*, requests=(), offers=(), agencies=(), document_counts=(),
                       pending_counts=(), payment_counts=(), checklist_totals=(),
                       checklist_completed=(), reviewed=()):
    """Nine scripted enrichment results in ``_enrich_many_bookings`` call order."""
    return [
        list(requests),
        list(offers),
        list(agencies),
        list(document_counts),
        list(pending_counts),
        list(payment_counts),
        list(checklist_totals),
        list(checklist_completed),
        list(reviewed),
    ]


class EnrichManyBookingsTests(unittest.TestCase):
    def test_multiple_bookings_enriched_correctly(self):
        b1 = make_booking(1)
        b2 = make_booking(2, request_id=102, offer_id=202)
        db = FakeDb(
            enrichment_results(
                requests=[make_request(101), make_request(102, destination="Osaka")],
                offers=[make_offer(201), make_offer(202, price=900.0, currency=None)],
                agencies=[make_agency(301)],
                document_counts=[(1, 3), (2, 1)],
                pending_counts=[(1, 1)],
                payment_counts=[(1, 2)],
                checklist_totals=[(1, 4), (2, 2)],
                checklist_completed=[(1, 3)],
                reviewed=[(1,)],
            )
        )

        tm._enrich_many_bookings(db, [b1, b2])

        self.assertEqual(b1.request_code, "TR-101")
        self.assertEqual(b1.destination, "Kyoto")
        self.assertEqual(b1.start_date, "2026-03-01")
        self.assertEqual(b1.duration, 7)
        self.assertEqual(b1.total_price, 1500.0)
        self.assertEqual(b1.currency, "USD")
        self.assertEqual(b1.agency_name, "Sky Travel")
        self.assertEqual(b1.agency_rating, 4.5)
        self.assertEqual(b1.agency_reviews_count, 12)
        self.assertEqual(b1.documents_count, 3)
        self.assertEqual(b1.pending_documents_count, 1)
        self.assertEqual(b1.payments_count, 2)
        self.assertEqual(b1.checklist_total, 4)
        self.assertEqual(b1.checklist_completed, 3)
        self.assertTrue(b1.review_submitted)
        self.assertIsNotNone(b1.offer_accepted)
        self.assertEqual(b1.agreement["destination"], "Kyoto")
        self.assertEqual(b1.agreement["total_price"], 1500.0)

        self.assertEqual(b2.destination, "Osaka")
        self.assertEqual(b2.total_price, 900.0)
        self.assertIsNone(b2.currency)  # invalid currency string -> None
        self.assertEqual(b2.documents_count, 1)
        self.assertEqual(b2.pending_documents_count, 0)
        self.assertEqual(b2.payments_count, 0)
        self.assertEqual(b2.checklist_total, 2)
        self.assertEqual(b2.checklist_completed, 0)
        self.assertFalse(b2.review_submitted)

    def test_query_count_is_constant(self):
        def enrich_and_count(n):
            bookings = [
                make_booking(i + 1, request_id=100 + i, offer_id=200 + i, agency_id=300 + i)
                for i in range(n)
            ]
            db = FakeDb(enrichment_results())
            tm._enrich_many_bookings(db, bookings)
            return db.query_calls

        one = enrich_and_count(1)
        five = enrich_and_count(5)
        fifty = enrich_and_count(50)

        self.assertEqual(one, five)
        self.assertEqual(one, fifty)
        # Far below the previous per-booking cost (9 queries per booking).
        self.assertLess(five, 9 * 5)

    def test_empty_list_issues_no_queries(self):
        db = FakeDb(enrichment_results())
        tm._enrich_many_bookings(db, [])
        self.assertEqual(db.query_calls, 0)

    def test_missing_optional_relationships(self):
        booking = make_booking(5)
        booking.request_code = "KEEP"
        booking.destination = "KEEP"
        booking.total_price = 42.0
        db = FakeDb(enrichment_results())  # nothing found for any batch

        tm._enrich_many_bookings(db, [booking])

        # Related records missing -> the pre-existing values are left untouched.
        self.assertEqual(booking.request_code, "KEEP")
        self.assertEqual(booking.destination, "KEEP")
        self.assertEqual(booking.total_price, 42.0)
        self.assertIsNone(booking.agency_name)
        # Offer-independent fields are always populated.
        self.assertIsNone(booking.offer_accepted)
        self.assertEqual(booking.documents_count, 0)
        self.assertEqual(booking.pending_documents_count, 0)
        self.assertEqual(booking.payments_count, 0)
        self.assertEqual(booking.checklist_total, 0)
        self.assertEqual(booking.checklist_completed, 0)
        self.assertFalse(booking.review_submitted)

    def test_single_booking_path_still_supported(self):
        booking = make_booking(1)
        db = FakeDb(
            enrichment_results(
                requests=[make_request(101)],
                offers=[make_offer(201)],
                agencies=[make_agency(301)],
                document_counts=[(1, 2)],
                checklist_totals=[(1, 1)],
                checklist_completed=[(1, 1)],
            )
        )

        tm._enrich_booking_summary(db, booking)

        self.assertEqual(db.query_calls, 9)
        self.assertEqual(booking.destination, "Kyoto")
        self.assertEqual(booking.documents_count, 2)
        self.assertEqual(booking.checklist_completed, 1)
        self.assertFalse(booking.review_submitted)


class BookingListEndpointTests(unittest.TestCase):
    def test_customer_list_enriches_in_batches(self):
        b1 = make_booking(1)
        b2 = make_booking(2, request_id=102, offer_id=202)
        db = FakeDb(
            [
                [b1, b2],  # the booking list query
                *enrichment_results(
                    requests=[make_request(101), make_request(102)],
                    offers=[make_offer(201), make_offer(202)],
                    agencies=[make_agency(301)],
                    document_counts=[(1, 2), (2, 1)],
                    checklist_totals=[(1, 3), (2, 1)],
                    checklist_completed=[(1, 1)],
                    reviewed=[(1,)],
                ),
            ]
        )
        user = types.SimpleNamespace(id=1, role=models.UserRole.USER, agency_id=None)

        rows = tm.list_my_trip_bookings(status=None, db=db, user=user)

        self.assertEqual(rows, [b1, b2])  # ordering preserved
        self.assertEqual(db.commit_calls, 1)
        self.assertEqual(db.query_calls, 10)  # 1 list query + 9 batched enrichment queries
        self.assertEqual(b1.documents_count, 2)
        self.assertEqual(b2.documents_count, 1)
        self.assertTrue(b1.review_submitted)
        self.assertFalse(b2.review_submitted)

    def test_customer_list_empty_result(self):
        db = FakeDb([[]])
        user = types.SimpleNamespace(id=1, role=models.UserRole.USER, agency_id=None)

        rows = tm.list_my_trip_bookings(status=None, db=db, user=user)

        self.assertEqual(rows, [])
        self.assertEqual(db.query_calls, 1)  # no enrichment queries
        self.assertEqual(db.commit_calls, 1)

    def test_agency_without_agency_id_is_forbidden(self):
        db = FakeDb([])
        user = types.SimpleNamespace(id=5, role=models.UserRole.AGENCY, agency_id=None)

        with self.assertRaises(HTTPException) as ctx:
            tm.list_my_trip_bookings(status=None, db=db, user=user)

        self.assertEqual(ctx.exception.status_code, 403)
        # The base booking query is constructed, but nothing is committed and no
        # enrichment queries run before the authorization error is raised.
        self.assertEqual(db.commit_calls, 0)
        self.assertEqual(db.query_calls, 1)

    def test_admin_list_enriches_in_batches(self):
        b1 = make_booking(1)
        b2 = make_booking(2)
        db = FakeDb(
            [
                [b1, b2],
                *enrichment_results(
                    requests=[make_request(101)],
                    offers=[make_offer(201)],
                    agencies=[make_agency(301)],
                    document_counts=[(1, 1)],
                    checklist_totals=[(1, 1), (2, 0)],
                ),
            ]
        )
        admin = types.SimpleNamespace(id=9, role=models.UserRole.ADMIN, agency_id=None)

        rows = tm.admin_list_trip_bookings(db=db, _=admin, __=admin)

        self.assertEqual(rows, [b1, b2])
        self.assertEqual(db.commit_calls, 1)
        self.assertEqual(db.query_calls, 10)
        self.assertEqual(b1.documents_count, 1)
        self.assertEqual(b2.documents_count, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
