"""Focused tests for booking eligibility on review upsert (R3).

``create_review`` validates booking eligibility *before* the ``existing`` upsert
branch. Previously the eligibility check only ran on the create path, so a user
with no eligible booking could still update an existing review. These tests
verify, without a database (``db`` is a scripted fake and the router is imported
in-process):

  * a user with an eligible booking (``completed`` / ``confirmed`` /
    ``in_progress``) can create a review,
  * a user with an eligible booking can update an existing review,
  * a user without an eligible booking cannot create a review (403),
  * a user without an eligible booking cannot update an existing review (403),
  * a user whose only booking is ineligible (e.g. ``pending``) is refused on both
    paths,
  * the eligibility check runs before the review lookup, so an ineligible user
    never reaches the existing-review branch.

Run with:
    backend/.venv/Scripts/python.exe tests/test_review_booking_eligibility.py
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from app import models, schemas  # noqa: E402
from app.routers import packages  # noqa: E402

ELIGIBLE_STATUSES = [
    models.BookingStatus.COMPLETED.value,
    models.BookingStatus.CONFIRMED.value,
    models.BookingStatus.IN_PROGRESS.value,
]


class FakeResult:
    """Query stub whose ``filter`` chain is inert and whose terminal returns the
    single scripted value for this query."""

    def __init__(self, result):
        self._result = result

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._result

    def all(self):
        return self._result if isinstance(self._result, list) else []


class FakeDb:
    """Scripted session consuming one queued result per ``query()`` call.

    ``query_calls`` lets a test assert how far a request progressed: the booking
    lookup is the second query, and the review lookup is the third, so an
    ineligible request must never issue the third query.
    """

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0
        self.added = []
        self.commit_calls = 0
        self.refresh_calls = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        return FakeResult(self._results.pop(0) if self._results else None)

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commit_calls += 1

    def refresh(self, obj):
        self.refresh_calls += 1


def make_package(pid=10):
    return types.SimpleNamespace(id=pid)


def make_booking(status, user_id=1, package_id=10):
    return types.SimpleNamespace(id=1, user_id=user_id, package_id=package_id, status=status)


def make_existing_review(user_id=1, package_id=10, rating=2, comment="old"):
    return models.Review(user_id=user_id, package_id=package_id, rating=rating, comment=comment)


def user(uid=1):
    return types.SimpleNamespace(id=uid)


def body(package_id=10, rating=5, comment="Great trip"):
    return schemas.ReviewCreate(package_id=package_id, rating=rating, comment=comment)


class EligibleUserTests(unittest.TestCase):
    def test_eligible_user_creates_review(self):
        for booking_status in ELIGIBLE_STATUSES:
            with self.subTest(booking_status=booking_status):
                db = FakeDb([make_package(10), make_booking(booking_status), None])

                review = packages.create_review(
                    package_id=10, body=body(rating=5, comment="Loved it"), user=user(1), db=db
                )

                self.assertEqual(review.package_id, 10)
                self.assertEqual(review.user_id, 1)
                self.assertEqual(review.rating, 5)
                self.assertEqual(review.comment, "Loved it")
                # package lookup, booking lookup, review lookup (none -> create).
                self.assertEqual(db.query_calls, 3)
                self.assertEqual(db.commit_calls, 1)
                self.assertEqual(db.refresh_calls, 1)

    def test_eligible_user_updates_existing_review(self):
        for booking_status in ELIGIBLE_STATUSES:
            with self.subTest(booking_status=booking_status):
                existing = make_existing_review(rating=2, comment="old")
                db = FakeDb([make_package(10), make_booking(booking_status), existing])

                result = packages.create_review(
                    package_id=10, body=body(rating=4, comment="Updated"), user=user(1), db=db
                )

                self.assertIs(result, existing)
                self.assertEqual(result.rating, 4)
                self.assertEqual(result.comment, "Updated")
                self.assertFalse(result.is_hidden)
                # No new Review row is added on the update path.
                self.assertEqual(db.added, [])
                self.assertEqual(db.commit_calls, 1)


class IneligibleUserTests(unittest.TestCase):
    def test_ineligible_user_cannot_create_review(self):
        db = FakeDb([make_package(10), None])  # no eligible booking

        with self.assertRaises(HTTPException) as ctx:
            packages.create_review(package_id=10, body=body(), user=user(1), db=db)

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Booking required to review")
        # Eligibility is checked before the review lookup: only 2 queries run.
        self.assertEqual(db.query_calls, 2)
        self.assertEqual(db.commit_calls, 0)

    def test_ineligible_user_cannot_update_existing_review(self):
        # An existing review is present, but the user has no eligible booking:
        # the upsert path must NOT bypass validation.
        existing = make_existing_review(rating=2, comment="old")
        db = FakeDb([make_package(10), None, existing])

        with self.assertRaises(HTTPException) as ctx:
            packages.create_review(package_id=10, body=body(rating=5), user=user(1), db=db)

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Booking required to review")
        # The existing review is never fetched nor mutated.
        self.assertEqual(db.query_calls, 2)
        self.assertEqual(existing.rating, 2)
        self.assertEqual(existing.comment, "old")
        self.assertEqual(db.commit_calls, 0)

    def test_non_eligible_booking_status_is_refused(self):
        for booking_status in (
            models.BookingStatus.PENDING.value,
            models.BookingStatus.CANCELLED.value,
            models.BookingStatus.PAYMENT_PENDING.value,
        ):
            with self.subTest(booking_status=booking_status):
                db = FakeDb([make_package(10), None])

                with self.assertRaises(HTTPException) as ctx:
                    packages.create_review(package_id=10, body=body(), user=user(1), db=db)

                self.assertEqual(ctx.exception.status_code, 403)

    def test_missing_package_short_circuits_before_booking_check(self):
        db = FakeDb([None])  # package lookup returns nothing

        with self.assertRaises(HTTPException) as ctx:
            packages.create_review(package_id=999, body=body(package_id=999), user=user(1), db=db)

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(db.query_calls, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
