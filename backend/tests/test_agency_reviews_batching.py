"""Focused tests for batched agency-review listing (F6).

``list_agency_reviews`` previously issued two queries per review (one ``Package``
lookup and one ``User`` lookup). It now keeps the same base ``Review``/``Package``
query and fetches the related packages and users in two batched ``IN`` queries.
These tests verify that:

  * multiple reviews across different packages/users are mapped correctly,
  * every response field and the review ordering are preserved exactly,
  * the query count is constant (3) for any non-empty result (1, 10, 50 reviews),
  * an empty result issues exactly one query and runs no batch query,
  * a missing package falls back to ``str(package_id)`` and a missing user to
    ``None``,
  * reviews sharing a package/user id are all resolved,
  * authorization still rejects a non-owner before the review queries (agency
    callers now first resolve their own `active` agency).

No database is used: ``db`` is a scripted fake and the router is imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_agency_reviews_batching.py
"""

import datetime
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from app import models  # noqa: E402
from app.routers import agencies  # noqa: E402


class FakeResult:
    """Chainable query stub; ``all()``/``first()`` unwrap the scripted result."""

    def __init__(self, result):
        self._result = result

    def join(self, *args, **kwargs):
        return self

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def distinct(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def all(self):
        return self._result

    def first(self):
        return self._result[0] if self._result else None

    def scalar(self):
        return self._result


class FakeDb:
    """Scripted session that counts ``query()`` calls.

    Results are returned in the order the queries are issued. An exhausted queue
    yields an empty result set.
    """

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        return FakeResult(self._results.pop(0) if self._results else [])


def make_review(rid, package_id, user_id, rating=5, comment=None, created_at=None):
    return types.SimpleNamespace(
        id=rid,
        package_id=package_id,
        user_id=user_id,
        rating=rating,
        comment=comment,
        created_at=created_at or datetime.datetime(2026, 1, 1, 12, 0, 0),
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


class BatchedReviewTests(unittest.TestCase):
    def test_multiple_reviews_different_packages_and_users(self):
        reviews = [
            make_review(3, 30, 300, rating=4, comment="c3", created_at=datetime.datetime(2026, 1, 3)),
            make_review(2, 20, 200, rating=5, comment="c2", created_at=datetime.datetime(2026, 1, 2)),
            make_review(1, 10, 100, rating=3, comment="c1", created_at=datetime.datetime(2026, 1, 1)),
        ]
        db = FakeDb(
            [
                reviews,
                [make_package(10, "Ten"), make_package(20, "Twenty"), make_package(30, "Thirty")],
                [make_user(100, "Ann"), make_user(200, "Bob"), make_user(300, "Cara")],
            ]
        )

        out = agencies.list_agency_reviews(agency_id=1, db=db, user=admin())

        self.assertEqual([o.id for o in out], [3, 2, 1])  # ordering preserved
        self.assertEqual([o.package_title for o in out], ["Thirty", "Twenty", "Ten"])
        self.assertEqual([o.rating for o in out], [4, 5, 3])
        self.assertEqual([o.comment for o in out], ["c3", "c2", "c1"])
        self.assertEqual([o.user.full_name for o in out], ["Cara", "Bob", "Ann"])
        self.assertEqual([o.package_id for o in out], [30, 20, 10])
        self.assertEqual(db.query_calls, 3)

    def test_exact_response_fields_and_ordering(self):
        created = datetime.datetime(2026, 2, 9, 8, 30, 0)
        reviews = [make_review(1, 10, 100, rating=5, comment="great", created_at=created)]
        db = FakeDb([[make_agency(7)], reviews, [make_package(10, "Kyoto Escape")], [make_user(100, "Ann Lee")]])

        out = agencies.list_agency_reviews(agency_id=7, db=db, user=agency_user(7))

        self.assertEqual(len(out), 1)
        item = out[0]
        self.assertEqual(item.id, 1)
        self.assertEqual(item.package_id, 10)
        self.assertEqual(item.package_title, "Kyoto Escape")
        self.assertEqual(item.rating, 5)
        self.assertEqual(item.comment, "great")
        self.assertEqual(item.created_at, created)
        self.assertEqual(item.user.id, 100)
        self.assertEqual(item.user.full_name, "Ann Lee")

    def test_query_count_is_constant(self):
        def listing_and_count(n):
            reviews = [
                make_review(i + 1, i + 1, 1, rating=5, comment=f"c{i}")
                for i in range(n)
            ]
            packages = [make_package(i + 1, f"P{i}") for i in range(n)]
            users = [make_user(1, "Shared")]
            db = FakeDb([reviews, packages, users])
            out = agencies.list_agency_reviews(agency_id=1, db=db, user=admin())
            self.assertEqual(len(out), n)
            return db.query_calls

        one = listing_and_count(1)
        ten = listing_and_count(10)
        fifty = listing_and_count(50)

        self.assertEqual(one, 3)
        self.assertEqual(ten, 3)
        self.assertEqual(fifty, 3)
        # Far below the previous per-review cost (1 + 2 * n).
        self.assertLess(fifty, 1 + 2 * 50)

    def test_empty_result_issues_single_query(self):
        db = FakeDb([[]])

        out = agencies.list_agency_reviews(agency_id=1, db=db, user=admin())

        self.assertEqual(out, [])
        self.assertEqual(db.query_calls, 1)

    def test_missing_package_and_user_fallbacks(self):
        # package 10 was deleted (not returned); user 100 is gone; user_id NULL.
        reviews = [
            make_review(1, 10, 100, rating=4, comment="x"),
            make_review(2, 20, None, rating=5, comment="y"),
        ]
        db = FakeDb([reviews, [], []])  # both batch queries return nothing

        out = agencies.list_agency_reviews(agency_id=1, db=db, user=admin())

        self.assertEqual(db.query_calls, 3)
        self.assertEqual(out[0].package_title, "10")  # str(package_id) fallback
        self.assertIsNone(out[0].user)
        self.assertEqual(out[1].package_title, "20")
        self.assertIsNone(out[1].user)

    def test_shared_package_and_user_ids(self):
        reviews = [
            make_review(1, 10, 100, rating=5),
            make_review(2, 10, 100, rating=4),
            make_review(3, 10, 200, rating=3),
        ]
        # One package and two users are fetched once and shared across reviews.
        db = FakeDb([reviews, [make_package(10, "Shared")], [make_user(100, "Ann"), make_user(200, "Bob")]])

        out = agencies.list_agency_reviews(agency_id=1, db=db, user=admin())

        self.assertEqual(db.query_calls, 3)
        self.assertEqual([o.package_title for o in out], ["Shared", "Shared", "Shared"])
        self.assertEqual([o.user.full_name for o in out], ["Ann", "Ann", "Bob"])


class AuthorizationTests(unittest.TestCase):
    def test_non_owner_agency_user_is_forbidden(self):
        db = FakeDb([])

        with self.assertRaises(HTTPException) as ctx:
            agencies.list_agency_reviews(agency_id=99, db=db, user=agency_user(7))

        self.assertEqual(ctx.exception.status_code, 403)
        # Authorization is resolved before the review queries; the single query is
        # the active-agency lookup (the user's own agency id, which resolves to none).
        self.assertEqual(db.query_calls, 1)

    def test_owning_agency_user_is_allowed(self):
        reviews = [make_review(1, 10, 100)]
        db = FakeDb([[make_agency(7)], reviews, [make_package(10, "Owned")], [make_user(100, "Ann")]])

        out = agencies.list_agency_reviews(agency_id=7, db=db, user=agency_user(7))

        self.assertEqual(len(out), 1)
        self.assertEqual(db.query_calls, 4)  # 1 active-agency lookup + 3 review queries


if __name__ == "__main__":
    unittest.main(verbosity=2)
