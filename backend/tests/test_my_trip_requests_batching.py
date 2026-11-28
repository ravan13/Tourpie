"""Focused tests for batched refresh in ``list_my_trip_requests`` (F7).

``list_my_trip_requests`` used to reload every returned request with a per-row
``db.refresh()`` (N SELECTs). It now performs a single ``TripRequest.id.in_(...)``
``populate_existing()`` query after ``commit()`` so the identity-mapped instances
are refreshed in one round trip.

These tests verify:

  * the query count is a constant 4 for 1, 10 and 50 rows,
  * an empty result issues exactly one query and runs no refresh query,
  * the lifecycle transition to ``EXPIRED`` still happens,
  * ``offers_count`` / ``matches_count`` enrichment is preserved (missing -> 0),
  * the returned ordering is preserved,
  * the existing status filters are still applied,
  * the refresh uses ``populate_existing()`` and never calls ``db.refresh()``.

No database is used: ``db`` is a scripted fake and the router is imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_my_trip_requests_batching.py
"""

import datetime
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models  # noqa: E402
from app.routers import trip_marketplace  # noqa: E402

_UTC = datetime.timezone.utc
# ``_utcnow()`` returns a timezone-aware value, so the fixtures must be aware too.
NOW = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=_UTC)
PAST = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=_UTC)
FUTURE = datetime.datetime(2027, 1, 1, 0, 0, 0, tzinfo=_UTC)


class FakeResult:
    """Chainable query stub recording filters and ``populate_existing`` usage."""

    def __init__(self, db, result):
        self._db = db
        self._result = result

    def join(self, *args, **kwargs):
        return self

    def filter(self, *args, **kwargs):
        self._db.filter_args[-1].append(args)
        return self

    def order_by(self, *args, **kwargs):
        return self

    def group_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def distinct(self, *args, **kwargs):
        return self

    def populate_existing(self):
        self._db.populate_existing_calls += 1
        return self

    def all(self):
        return self._result

    def first(self):
        return self._result[0] if self._result else None

    def scalar(self):
        return self._result


class FakeDb:
    """Scripted session counting queries and lifecycle/commit calls."""

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0
        self.filter_args = []
        self.populate_existing_calls = 0
        self.refresh_calls = 0
        self.flush_calls = 0
        self.commit_calls = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        self.filter_args.append([])
        return FakeResult(self, self._results.pop(0) if self._results else [])

    def flush(self):
        self.flush_calls += 1

    def commit(self):
        self.commit_calls += 1

    def refresh(self, obj):
        self.refresh_calls += 1


def make_request(rid, status=models.TripRequestStatus.RECEIVING_OFFERS, expires_at=None, created_at=None):
    return types.SimpleNamespace(
        id=rid,
        status=status,
        expires_at=expires_at,
        created_at=created_at or NOW,
    )


def user():
    return types.SimpleNamespace(id=1, role=models.UserRole.USER, agency_id=None)


def call_me(db, status=None):
    return trip_marketplace.list_my_trip_requests(status=status, db=db, user=user(), _={})


class QueryCountTests(unittest.TestCase):
    def _run(self, n):
        rows = [make_request(i + 1, status=models.TripRequestStatus.RECEIVING_OFFERS) for i in range(n)]
        offer_counts = [(r.id, 2) for r in rows]
        match_counts = [(r.id, 1) for r in rows]
        db = FakeDb([rows, offer_counts, match_counts, rows])
        out = call_me(db)
        self.assertEqual(len(out), n)
        return db

    def test_one_row_uses_four_queries(self):
        self.assertEqual(self._run(1).query_calls, 4)

    def test_ten_rows_use_four_queries(self):
        self.assertEqual(self._run(10).query_calls, 4)

    def test_fifty_rows_use_four_queries(self):
        db = self._run(50)
        self.assertEqual(db.query_calls, 4)
        # Far below the previous per-row cost (3 + n).
        self.assertLess(db.query_calls, 3 + 50)

    def test_empty_result_uses_one_query(self):
        db = FakeDb([[]])

        out = call_me(db)

        self.assertEqual(out, [])
        self.assertEqual(db.query_calls, 1)
        self.assertEqual(db.populate_existing_calls, 0)
        self.assertEqual(db.commit_calls, 1)


class RefreshTests(unittest.TestCase):
    def test_refresh_uses_populate_existing(self):
        rows = [make_request(1), make_request(2)]
        db = FakeDb([rows, [(1, 1), (2, 0)], [(1, 0)], rows])

        call_me(db)

        self.assertEqual(db.populate_existing_calls, 1)

    def test_no_per_row_refresh_calls(self):
        rows = [make_request(i + 1) for i in range(5)]
        db = FakeDb([rows, [(r.id, 1) for r in rows], [(r.id, 1) for r in rows], rows])

        call_me(db)

        self.assertEqual(db.refresh_calls, 0)


class EnrichmentTests(unittest.TestCase):
    def test_counts_are_populated(self):
        rows = [make_request(1), make_request(2)]
        db = FakeDb([rows, [(1, 3), (2, 1)], [(1, 1)], rows])

        out = call_me(db)

        by_id = {r.id: r for r in out}
        self.assertEqual(by_id[1].offers_count, 3)
        self.assertEqual(by_id[1].matches_count, 1)
        self.assertEqual(by_id[2].offers_count, 1)
        self.assertEqual(by_id[2].matches_count, 0)

    def test_missing_counts_default_to_zero(self):
        rows = [make_request(1), make_request(2)]
        db = FakeDb([rows, [], [], rows])

        out = call_me(db)

        for r in out:
            self.assertEqual(r.offers_count, 0)
            self.assertEqual(r.matches_count, 0)


class LifecycleTests(unittest.TestCase):
    def test_expired_request_transitions_to_expired(self):
        live = make_request(1, status=models.TripRequestStatus.RECEIVING_OFFERS, expires_at=FUTURE)
        stale = make_request(2, status=models.TripRequestStatus.RECEIVING_OFFERS, expires_at=PAST)
        db = FakeDb([[live, stale], [], [], [live, stale]])

        out = call_me(db)

        by_id = {r.id: r for r in out}
        self.assertEqual(by_id[1].status, models.TripRequestStatus.RECEIVING_OFFERS)
        self.assertEqual(by_id[2].status, models.TripRequestStatus.EXPIRED)

    def test_terminal_status_is_not_expired(self):
        row = make_request(1, status=models.TripRequestStatus.COMPLETED, expires_at=PAST)
        db = FakeDb([[row], [], [], [row]])

        out = call_me(db)

        self.assertEqual(out[0].status, models.TripRequestStatus.COMPLETED)


class OrderingAndFilterTests(unittest.TestCase):
    def test_original_ordering_is_preserved(self):
        rows = [make_request(3), make_request(2), make_request(1)]
        db = FakeDb([rows, [], [], rows])

        out = call_me(db)

        self.assertEqual([r.id for r in out], [3, 2, 1])

    def test_no_status_filter_applies_two_base_filters(self):
        db = FakeDb([[], [], []])
        call_me(db, status=None)
        # user_id filter + archived-exclusion filter.
        self.assertEqual(len(db.filter_args[0]), 2)

    def test_drafts_filter_is_applied(self):
        db = FakeDb([[], [], []])
        call_me(db, status="drafts")
        # user_id + status==DRAFT + archived exclusion.
        self.assertEqual(len(db.filter_args[0]), 3)

    def test_active_filter_is_applied(self):
        db = FakeDb([[], [], []])
        call_me(db, status="active")
        self.assertEqual(len(db.filter_args[0]), 3)

    def test_archived_filter_skips_exclusion(self):
        db = FakeDb([[], [], []])
        call_me(db, status="archived")
        # user_id + status==ARCHIVED, and include_archived skips the exclusion.
        self.assertEqual(len(db.filter_args[0]), 2)


class TransactionTests(unittest.TestCase):
    def test_commit_and_flush_still_happen(self):
        rows = [make_request(1, status=models.TripRequestStatus.RECEIVING_OFFERS, expires_at=PAST)]
        db = FakeDb([rows, [], [], rows])

        call_me(db)

        self.assertEqual(db.commit_calls, 1)
        # One lifecycle flush (status changed) and one explicit flush in the handler.
        self.assertGreaterEqual(db.flush_calls, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
