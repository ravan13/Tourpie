"""Focused tests for the package-details "Book Now" booking-request flow.

The "Book Now" button must submit a *booking request* through the existing
``POST /bookings`` endpoint (``bookings.create_booking``) and must NOT initiate
payment — payment is only started after the agency confirms. These tests pin
that behaviour at the router layer using an in-memory SQLite database (no
hosted/production connection) and by invoking the handler directly in-process.
"""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import bookings  # noqa: E402

PASSWORD = "StrongPass1"


class BookingRequestFlowTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(
            bind=engine, autoflush=False, autocommit=False, expire_on_commit=False
        )
        self.db = self.Session()
        self.addCleanup(self.db.close)

    # -- fixtures ---------------------------------------------------------
    def seed_user(self):
        user = models.User(
            email="traveller@example.com",
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name="Traveller",
            role=models.UserRole.USER,
            is_verified=True,
            is_email_verified=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def seed_package(self, status="active", price=200.0):
        pkg = models.Package(
            title="Bali Escape",
            description="d",
            price=price,
            status=status,
            base_currency="USD",
            pricing_mode="auto",
            destination="Bali",
            duration_days=5,
            capacity=10,
        )
        self.db.add(pkg)
        self.db.commit()
        self.db.refresh(pkg)
        return pkg

    # -- tests ------------------------------------------------------------
    def test_booking_request_persists_as_pending_without_initiating_payment(self):
        user = self.seed_user()
        pkg = self.seed_package()
        travel = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=15)

        result = bookings.create_booking(
            schemas.BookingCreate(
                package_id=pkg.id,
                travel_date=travel,
                number_of_people=2,
                additional_requests="Window seat",
                currency="USD",
            ),
            user=user,
            db=self.db,
        )

        self.assertEqual(result.status, models.BookingStatus.PENDING.value)
        self.assertEqual(result.payment_status, "none")
        self.assertIsNone(result.payment_reference)
        self.assertEqual(result.user_id, user.id)
        self.assertEqual(result.total_price, 400.0)

        row = self.db.query(models.Booking).filter(models.Booking.id == result.id).one()
        self.assertEqual(row.status, models.BookingStatus.PENDING.value)
        self.assertEqual(row.payment_status, "none")
        self.assertIsNone(row.payment_reference)

    def test_booking_request_rejects_non_active_package(self):
        user = self.seed_user()
        pkg = self.seed_package(status="draft")
        travel = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=15)

        with self.assertRaises(HTTPException) as ctx:
            bookings.create_booking(
                schemas.BookingCreate(
                    package_id=pkg.id,
                    travel_date=travel,
                    number_of_people=1,
                ),
                user=user,
                db=self.db,
            )

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.detail, "Package is not bookable")


if __name__ == "__main__":
    unittest.main()
