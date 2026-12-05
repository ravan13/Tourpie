"""Focused tests for nullable ``user_id`` on the Booking/Review response schemas.

``models.Booking.user_id`` and ``models.Review.user_id`` are nullable, but the
``schemas.Booking`` / ``schemas.Review`` response fields were declared as required
``int``. Serializing a row whose ``user_id`` is ``NULL`` therefore raised a Pydantic
validation error. Both fields are now ``Optional[int] = None``; ``ReviewWithUser``
inherits the change and keeps its optional related ``user``.

Run with:
    backend/.venv/Scripts/python.exe tests/test_schema_nullable_user_ids.py
"""

import datetime
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import schemas  # noqa: E402

NOW = datetime.datetime(2026, 6, 1, 12, 0, 0)


def make_booking(user_id):
    """A standalone row-like object exercising the ``Booking`` response schema."""
    return types.SimpleNamespace(
        id=1,
        package_id=2,
        travel_date=NOW,
        number_of_people=2,
        additional_requests=None,
        currency=None,
        user_id=user_id,
        total_price=100.0,
        offered_total_price=None,
        booking_date=NOW,
        status="pending",
        payment_status=None,
        payment_reference=None,
        more_info_message=None,
        offer_message=None,
        offer_sent_at=None,
        accepted_at=None,
        confirmed_at=None,
        rejected_at=None,
        package=None,
    )


def make_review(user_id, user=None):
    """A standalone row-like object exercising the ``Review`` response schema."""
    return types.SimpleNamespace(
        id=1,
        package_id=2,
        rating=5,
        comment=None,
        user_id=user_id,
        created_at=NOW,
        user=user,
    )


class BookingUserIdNullabilityTests(unittest.TestCase):
    def test_null_user_id_serializes(self):
        booking = schemas.Booking.model_validate(make_booking(None))

        self.assertIsNone(booking.user_id)
        self.assertIsNone(booking.model_dump()["user_id"])

    def test_integer_user_id_is_preserved(self):
        booking = schemas.Booking.model_validate(make_booking(42))

        self.assertEqual(booking.user_id, 42)
        self.assertEqual(booking.model_dump()["user_id"], 42)

    def test_missing_user_id_defaults_to_none(self):
        data = make_booking(7)
        del data.user_id

        booking = schemas.Booking.model_validate(data)

        self.assertIsNone(booking.user_id)


class ReviewUserIdNullabilityTests(unittest.TestCase):
    def test_null_user_id_serializes(self):
        review = schemas.Review.model_validate(make_review(None))

        self.assertIsNone(review.user_id)
        self.assertIsNone(review.model_dump()["user_id"])

    def test_integer_user_id_is_preserved(self):
        review = schemas.Review.model_validate(make_review(42))

        self.assertEqual(review.user_id, 42)

    def test_review_with_user_accepts_null_user_id(self):
        review = schemas.ReviewWithUser.model_validate(make_review(None, user=None))

        self.assertIsNone(review.user_id)
        self.assertIsNone(review.user)

    def test_review_with_user_keeps_optional_related_user(self):
        related = types.SimpleNamespace(id=42, full_name="Ann Lee", avatar_url=None)
        review = schemas.ReviewWithUser.model_validate(make_review(42, user=related))

        self.assertEqual(review.user_id, 42)
        self.assertIsNotNone(review.user)
        self.assertEqual(review.user.id, 42)
        self.assertEqual(review.user.full_name, "Ann Lee")


if __name__ == "__main__":
    unittest.main(verbosity=2)
