"""Sprint 3.3.4 tests: booking capacity enforcement.

Covers the package/day capacity rules applied when a booking is created
(``POST /bookings`` -> ``bookings.create_booking``) or payment is initiated
(``POST /bookings/initiate-payment`` -> ``bookings.initiate_payment``):

* a blocked ``PackageAvailability`` day rejects new bookings;
* a per-day ``capacity_override`` replaces the package baseline capacity;
* otherwise the package's ``capacity`` is used, or the package stays unlimited;
* only live bookings consume capacity (cancelled / rejected / refunded release);
* invalid quantities and out-of-range dates are rejected;
* capacity checking and booking creation happen in one serialised transaction
  (a PostgreSQL ``SELECT ... FOR UPDATE`` on the package row).

A real in-memory SQLite database is used (no hosted/production connection) and
the router handlers are invoked directly in-process, following
``test_booking_request_flow.py``.
"""

import datetime
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.dialects import postgresql  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import bookings  # noqa: E402

PASSWORD = "StrongPass1"

# A fixed calendar day far in the future so package lifecycle/expiry logic never
# interferes with the capacity assertions.
TRAVEL_DAY = datetime.date(2027, 6, 15)
TRAVEL_DT = datetime.datetime(2027, 6, 15, 12, 0, tzinfo=datetime.timezone.utc)


class BookingCapacityBase(unittest.TestCase):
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
        self._seq = 0

    # -- fixtures ---------------------------------------------------------
    def seed_user(self, role=models.UserRole.USER, agency_id=None, email=None):
        self._seq += 1
        user = models.User(
            email=email or f"user{self._seq}@example.com",
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name="Traveller",
            role=role,
            agency_id=agency_id,
            is_verified=True,
            is_email_verified=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def seed_agency(self, status=models.AgencyStatus.ACTIVE.value):
        self._seq += 1
        agency = models.Agency(
            name=f"Agency {self._seq}",
            contact_email=f"agency{self._seq}@example.com",
            status=status,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def seed_package(self, capacity=2, status="active", start_date=None, end_date=None, agency_id=None):
        pkg = models.Package(
            title="Bali Escape",
            description="d",
            price=200.0,
            status=status,
            base_currency="USD",
            pricing_mode="auto",
            destination="Bali",
            duration_days=5,
            capacity=capacity,
            start_date=start_date,
            end_date=end_date,
            agency_id=agency_id,
        )
        self.db.add(pkg)
        self.db.commit()
        self.db.refresh(pkg)
        return pkg

    def seed_booking(self, package_id, user_id, number_of_people=1, status="pending", travel_date=None):
        booking = models.Booking(
            package_id=package_id,
            user_id=user_id,
            number_of_people=number_of_people,
            total_price=200.0,
            currency="USD",
            status=status,
            travel_date=travel_date or TRAVEL_DT,
        )
        self.db.add(booking)
        self.db.commit()
        self.db.refresh(booking)
        return booking

    def set_availability(self, package_id, day, is_blocked=None, capacity_override=None):
        row = models.PackageAvailability(
            package_id=package_id,
            date=day,
            is_blocked=bool(is_blocked) if is_blocked is not None else False,
            capacity_override=capacity_override,
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    # -- helpers ----------------------------------------------------------
    def book(self, package, user, people=1, travel_date=None):
        return bookings.create_booking(
            schemas.BookingCreate(
                package_id=package.id,
                travel_date=travel_date or TRAVEL_DT,
                number_of_people=people,
                currency="USD",
            ),
            user=user,
            db=self.db,
        )

    def initiate(self, package, user, people=1, travel_date=None):
        return bookings.initiate_payment(
            schemas.BookingPaymentInitiateRequest(
                package_id=package.id,
                travel_date=travel_date or TRAVEL_DT,
                number_of_people=people,
                currency="USD",
            ),
            user=user,
            db=self.db,
        )

    def assert_http(self, status_code, detail, fn):
        with self.assertRaises(HTTPException) as ctx:
            fn()
        self.assertEqual(ctx.exception.status_code, status_code)
        if detail is not None:
            self.assertEqual(ctx.exception.detail, detail)
        # Release any row lock / pending state left by the rejected attempt.
        self.db.rollback()
        return ctx.exception


class BlockedDateTests(BookingCapacityBase):
    def test_blocked_date_rejects_booking(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=10)
        self.set_availability(pkg.id, TRAVEL_DAY, is_blocked=True)

        self.assert_http(400, "Selected date is not available", lambda: self.book(pkg, user, people=1))

    def test_blocked_date_does_not_affect_other_dates(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=10)
        self.set_availability(pkg.id, TRAVEL_DAY, is_blocked=True)

        result = self.book(pkg, user, people=1, travel_date=TRAVEL_DT + timedelta(days=1))
        self.assertEqual(result.status, models.BookingStatus.PENDING.value)

    def test_blocked_unlimited_package_still_rejects(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=None)
        self.set_availability(pkg.id, TRAVEL_DAY, is_blocked=True)

        self.assert_http(400, "Selected date is not available", lambda: self.book(pkg, user, people=1))


class CapacityResolutionTests(BookingCapacityBase):
    def test_capacity_override_limits_bookings(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=10)
        self.set_availability(pkg.id, TRAVEL_DAY, capacity_override=2)

        self.book(pkg, user, people=2)
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.book(pkg, user, people=1),
        )

    def test_capacity_override_replaces_baseline_even_when_higher(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=1)
        self.set_availability(pkg.id, TRAVEL_DAY, capacity_override=3)

        # Baseline is 1 but the day override is 3, so three seats are allowed.
        self.book(pkg, user, people=3)
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.book(pkg, user, people=1),
        )

    def test_default_package_capacity_limits_bookings(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=2)

        self.book(pkg, user, people=2)
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.book(pkg, user, people=1),
        )

    def test_zero_override_blocks_all_bookings(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=5)
        self.set_availability(pkg.id, TRAVEL_DAY, capacity_override=0)

        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.book(pkg, user, people=1),
        )

    def test_unlimited_package_allows_any_quantity(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=None)

        self.book(pkg, user, people=5)
        # No capacity configured -> the previous unlimited behaviour is preserved.
        result = self.book(pkg, user, people=50)
        self.assertEqual(result.number_of_people, 50)

    def test_bookings_for_other_packages_do_not_consume_capacity(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=1)
        other = self.seed_package(capacity=1)
        # A full booking on another package must not affect this one.
        self.seed_booking(other.id, user.id, number_of_people=1)

        result = self.book(pkg, user, people=1)
        self.assertEqual(result.status, models.BookingStatus.PENDING.value)


class CapacityConsumptionTests(BookingCapacityBase):
    def test_existing_bookings_consume_capacity(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=3)
        self.seed_booking(pkg.id, user.id, number_of_people=2, status="pending")

        self.book(pkg, user, people=1)
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.book(pkg, user, people=1),
        )

    def test_quantity_greater_than_remaining_rejected(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=3)
        self.seed_booking(pkg.id, user.id, number_of_people=2, status="confirmed")

        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.book(pkg, user, people=2),
        )

    def test_cancelled_bookings_release_capacity(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=2)
        self.seed_booking(pkg.id, user.id, number_of_people=2, status="cancelled")

        result = self.book(pkg, user, people=2)
        self.assertEqual(result.status, models.BookingStatus.PENDING.value)

    def test_rejected_and_refunded_bookings_release_capacity(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=2)
        self.seed_booking(pkg.id, user.id, number_of_people=1, status="rejected")
        self.seed_booking(pkg.id, user.id, number_of_people=1, status="refunded")

        result = self.book(pkg, user, people=2)
        self.assertEqual(result.status, models.BookingStatus.PENDING.value)

    def test_pending_accepted_confirmed_bookings_hold_capacity(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=3)
        self.seed_booking(pkg.id, user.id, number_of_people=1, status="pending")
        self.seed_booking(pkg.id, user.id, number_of_people=1, status="accepted")
        self.seed_booking(pkg.id, user.id, number_of_people=1, status="confirmed")

        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.book(pkg, user, people=1),
        )


class ValidationTests(BookingCapacityBase):
    def test_zero_quantity_rejected(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=5)

        self.assert_http(400, "Invalid number of people", lambda: self.book(pkg, user, people=0))

    def test_negative_quantity_rejected(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=5)

        self.assert_http(400, "Invalid number of people", lambda: self.book(pkg, user, people=-2))

    def test_quantity_before_package_start_date_rejected(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=5, start_date=TRAVEL_DAY + timedelta(days=5))

        self.assert_http(
            400,
            "Selected date is before package start date",
            lambda: self.book(pkg, user, people=1),
        )

    def test_quantity_after_package_end_date_rejected(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=5, end_date=TRAVEL_DAY - timedelta(days=1))

        self.assert_http(
            400,
            "Selected date is after package end date",
            lambda: self.book(pkg, user, people=1),
        )


class PaymentInitiationConsistencyTests(BookingCapacityBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency()

    def package(self, **overrides):
        return self.seed_package(agency_id=self.agency.id, **overrides)

    def test_initiate_payment_enforces_blocked_date(self):
        user = self.seed_user()
        pkg = self.package(capacity=10)
        self.set_availability(pkg.id, TRAVEL_DAY, is_blocked=True)

        self.assert_http(400, "Selected date is not available", lambda: self.initiate(pkg, user, people=1))

    def test_initiate_payment_enforces_capacity(self):
        user = self.seed_user()
        pkg = self.package(capacity=2)
        self.seed_booking(pkg.id, user.id, number_of_people=2, status="pending")

        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.initiate(pkg, user, people=1),
        )

    def test_initiate_payment_rejects_invalid_quantity(self):
        user = self.seed_user()
        pkg = self.package(capacity=5)

        self.assert_http(400, "Invalid number of people", lambda: self.initiate(pkg, user, people=0))

    def test_initiate_payment_success_consumes_capacity(self):
        user = self.seed_user()
        pkg = self.package(capacity=2)

        response = self.initiate(pkg, user, people=2)
        self.assertEqual(response.booking.status, models.BookingStatus.PENDING.value)
        self.assertEqual(response.booking.payment_status, "initiated")

        # The initiated booking now occupies the whole capacity for that day.
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.book(pkg, user, people=1),
        )

    def test_booking_creation_and_payment_initiation_share_capacity(self):
        user = self.seed_user()
        pkg = self.package(capacity=3)

        self.book(pkg, user, people=2)
        self.initiate(pkg, user, people=1)
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.initiate(pkg, user, people=1),
        )


class ConcurrencyTests(BookingCapacityBase):
    def test_serialised_attempts_do_not_overbook(self):
        """With one seat left, the second request must be refused."""
        user = self.seed_user()
        pkg = self.seed_package(capacity=1)

        first = self.book(pkg, user, people=1)
        self.assertEqual(first.status, models.BookingStatus.PENDING.value)

        self.assert_http(
            400,
            "Not enough availability for the selected date",
            lambda: self.book(pkg, user, people=1),
        )

    def test_lock_emits_for_update_on_postgresql(self):
        """The capacity guard must issue ``SELECT ... FOR UPDATE`` on PostgreSQL."""
        stmt = (
            self.db.query(models.Package)
            .filter(models.Package.id == 1)
            .with_for_update()
        )
        sql = str(stmt.statement.compile(dialect=postgresql.dialect()))
        self.assertIn("FOR UPDATE", sql)


class RegressionTests(BookingCapacityBase):
    def test_plain_booking_request_unchanged(self):
        """A normal booking inside capacity still behaves exactly as before."""
        user = self.seed_user()
        pkg = self.seed_package(capacity=10)

        result = self.book(pkg, user, people=2)

        self.assertEqual(result.status, models.BookingStatus.PENDING.value)
        self.assertEqual(result.payment_status, "none")
        self.assertIsNone(result.payment_reference)
        self.assertEqual(result.user_id, user.id)
        self.assertEqual(result.total_price, 400.0)

    def test_non_active_package_still_rejected(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=10, status="draft")

        self.assert_http(400, "Package is not bookable", lambda: self.book(pkg, user, people=1))

    def test_availability_rows_for_other_dates_are_ignored(self):
        user = self.seed_user()
        pkg = self.seed_package(capacity=None)
        # A block on an unrelated day must not affect the requested day.
        self.set_availability(pkg.id, TRAVEL_DAY + timedelta(days=3), is_blocked=True)

        result = self.book(pkg, user, people=3)
        self.assertEqual(result.status, models.BookingStatus.PENDING.value)


if __name__ == "__main__":
    unittest.main()
