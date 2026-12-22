"""Focused tests for hidden-review exclusion in the agency review list (R8).

``list_agency_reviews`` (``GET /agencies/{agency_id}/reviews``) now applies
``Review.is_hidden IS false`` to its base query, so an agency user can no longer
retrieve hidden review content through this endpoint. These tests verify the
hidden-review predicate is emitted for both the admin path and the owning-agency
path, while the existing response fields, ordering and batched lookups are
preserved.

No database is used: ``db`` is a scripted fake and the router is imported
in-process.

Run with:
    backend/.venv/Scripts/python.exe tests/test_agency_reviews_hidden.py
"""

import datetime
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.dialects import postgresql  # noqa: E402
from app import models  # noqa: E402
from app.routers import agencies  # noqa: E402


class FakeResult:
    """Chainable query stub recording filters; terminal methods return the
    scripted result for the query."""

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

    def limit(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def all(self):
        return self._result if isinstance(self._result, list) else []

    def first(self):
        if isinstance(self._result, list) and self._result:
            return self._result[0]
        return None


class FakeDb:
    """Scripted session. Consumes one queued result per ``query()`` call."""

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0
        self.filter_args = []

    def query(self, *args, **kwargs):
        self.query_calls += 1
        self.filter_args.append([])
        return FakeResult(self, self._results.pop(0) if self._results else [])


def compiled_filters(db, query_index):
    parts = []
    for args in db.filter_args[query_index]:
        parts.extend(
            str(arg.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            for arg in args
        )
    return " ".join(parts)


def make_review(rid, package_id=10, user_id=100, rating=5, comment="ok"):
    return types.SimpleNamespace(
        id=rid,
        package_id=package_id,
        user_id=user_id,
        rating=rating,
        comment=comment,
        created_at=datetime.datetime(2026, 1, 1, 12, 0, 0),
    )


def make_package(pid, title):
    return types.SimpleNamespace(id=pid, title=title)


def make_user(uid, full_name):
    return types.SimpleNamespace(id=uid, full_name=full_name)


def make_agency(agency_id, status=models.AgencyStatus.ACTIVE.value):
    return types.SimpleNamespace(id=agency_id, status=status, name=f"Agency {agency_id}")


def admin():
    return types.SimpleNamespace(id=1, role=models.UserRole.ADMIN, agency_id=None)


def agency_user(agency_id):
    return types.SimpleNamespace(id=2, role=models.UserRole.AGENCY, agency_id=agency_id)


class AgencyHiddenReviewTests(unittest.TestCase):
    def test_admin_path_filters_hidden_reviews(self):
        # Empty review result -> the base query is the only query issued.
        db = FakeDb([[]])

        out = agencies.list_agency_reviews(agency_id=1, db=db, user=admin())

        self.assertEqual(out, [])
        self.assertEqual(db.query_calls, 1)
        compiled = compiled_filters(db, 0)
        self.assertIn("is_hidden", compiled)
        self.assertIn("false", compiled.lower())

    def test_owning_agency_path_filters_hidden_reviews(self):
        review = make_review(1)
        db = FakeDb([[make_agency(7)], [review], [make_package(10, "Owned")], [make_user(100, "Ann")]])

        out = agencies.list_agency_reviews(agency_id=7, db=db, user=agency_user(7))

        # Response fields and batched lookups preserved.
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].package_title, "Owned")
        self.assertEqual(out[0].user.full_name, "Ann")
        # Query 0 = active-agency lookup, query 1 = review listing.
        self.assertIn("is_hidden", compiled_filters(db, 1))
        self.assertIn("false", compiled_filters(db, 1).lower())

    def test_visible_reviews_are_still_returned(self):
        reviews = [make_review(2, comment="b"), make_review(1, comment="a")]
        db = FakeDb([reviews, [make_package(10, "P")], [make_user(100, "Ann")]])

        out = agencies.list_agency_reviews(agency_id=1, db=db, user=admin())

        self.assertEqual([o.id for o in out], [2, 1])
        self.assertEqual([o.comment for o in out], ["b", "a"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
