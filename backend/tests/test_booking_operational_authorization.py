"""Step 6C authorization tests for the bookings router agency operations.

Agency booking-management endpoints previously did an ad-hoc
``user.role == "agency" and user.agency_id`` check and compared the booking's
package to ``user.agency_id or <client agency_id>``. Step 6C routes every
agency-side operation through the shared ``require_approved_agency`` dependency
(via the local ``bookings._authorize_booking_agency`` helper):

  * the caller must hold the ``agency`` role and own an existing agency whose
    canonical status is ``active`` (``pending`` / ``rejected`` / ``suspended`` /
    ``deleted`` are denied);
  * ownership is verified through the authoritative relationship — a booking has
    no ``agency_id`` of its own, so it belongs to an agency solely through
    ``booking.package.agency_id``;
  * any client-supplied agency id is ignored.

Admins keep their dedicated routes and their existing (agency-only) denial on the
agency booking operations; customers keep access to their own bookings only.

A real in-memory SQLite database is used (no hosted/production connection) and
the router handlers are invoked directly in-process.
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

from app import auth, deps, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import bookings  # noqa: E402

PASSWORD = "StrongPass1"

NON_ACTIVE_STATUSES = (
    models.AgencyStatus.PENDING.value,
    models.AgencyStatus.REJECTED.value,
    models.AgencyStatus.SUSPENDED.value,
    models.AgencyStatus.DELETED.value,
)


def dependency_calls(dependant):
    calls = []
    for dep in dependant.dependencies:
        calls.append(dep.call)
        calls.extend(dependency_calls(dep))
    return calls


class BookingAuthorizationBase(unittest.TestCase):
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
    def seed_user(self, email, role, agency_id=None):
        user = models.User(
            email=email,
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name=email.split("@")[0],
            role=role,
            agency_id=agency_id,
            is_verified=True,
            is_email_verified=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def seed_agency(self, name="Agency", status=models.AgencyStatus.ACTIVE.value):
        self._seq += 1
        agency = models.Agency(
            name=f"{name} {self._seq}",
            contact_email=f"a{self._seq}@example.com",
            status=status,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def seed_package(self, agency_id, title="Package", status="active", price=100.0, base_currency="USD"):
        pkg = models.Package(
            title=title,
            description="d",
            price=price,
            status=status,
            base_currency=base_currency,
            pricing_mode="auto",
            destination="Baku",
            duration_days=3,
            capacity=2,
            agency_id=agency_id,
        )
        self.db.add(pkg)
        self.db.commit()
        self.db.refresh(pkg)
        return pkg

    def seed_booking(self, package_id, user_id, status="pending", total_price=100.0, number_of_people=1, offered_total_price=None):
        booking = models.Booking(
            package_id=package_id,
            user_id=user_id,
            number_of_people=number_of_people,
            total_price=total_price,
            offered_total_price=offered_total_price,
            currency="USD",
            status=status,
            travel_date=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=10),
        )
        self.db.add(booking)
        self.db.commit()
        self.db.refresh(booking)
        return booking

    def admin_user(self):
        return self.seed_user("admin@example.com", models.UserRole.ADMIN)

    def customer_user(self, email="customer@example.com"):
        return self.seed_user(email, models.UserRole.USER)

    def agency_user(self, agency_id, email=None):
        return self.seed_user(email or f"agency-{agency_id}@example.com", models.UserRole.AGENCY, agency_id=agency_id)

    # -- invocation isolation --------------------------------------------
    def isolate(self, fn):
        """Run ``fn`` on a session that carries no dirty ORM state.

        ``_format_package`` rewrites stored JSON strings on ``Package`` instances
        into Python lists/dicts. Those instances would be flushed back as lists on
        the next autoflush/commit, which SQLite rejects. Dropping instances before
        and after each direct, in-process handler call keeps operations isolated —
        the same ``expunge_all`` convention used by the package tests. This touches
        only the test session.
        """
        self.db.expunge_all()
        try:
            return fn()
        finally:
            self.db.expunge_all()

    # -- operation sets ---------------------------------------------------
    def agency_ops(self, user, booking_id, agency_id):
        return [
            ("list", lambda: self.isolate(lambda: bookings.get_agency_booking_requests(
                agency_id, user=user, db=self.db))),
            ("accept", lambda: self.isolate(lambda: bookings.accept_booking(
                booking_id, agency_id, user=user, db=self.db))),
            ("reject", lambda: self.isolate(lambda: bookings.reject_booking(
                booking_id, agency_id, user=user, db=self.db))),
            ("request-more-info", lambda: self.isolate(lambda: bookings.request_more_info(
                booking_id, agency_id, schemas.BookingRequestMoreInfoRequest(message="Need more info"), user=user, db=self.db))),
            ("change-price", lambda: self.isolate(lambda: bookings.change_price(
                booking_id, agency_id, schemas.BookingChangePriceRequest(offered_total_price=150.0), user=user, db=self.db))),
            ("send-offer", lambda: self.isolate(lambda: bookings.send_offer(
                booking_id, agency_id, schemas.BookingSendOfferRequest(offered_total_price=150.0), user=user, db=self.db))),
            ("start", lambda: self.isolate(lambda: bookings.start_booking(
                booking_id, agency_id, user=user, db=self.db))),
            ("complete", lambda: self.isolate(lambda: bookings.complete_booking(
                booking_id, agency_id, user=user, db=self.db))),
        ]

    def agency_booking_ops(self, user, booking_id, agency_id):
        """Agency ops that act on one specific booking (excludes the scoped list)."""
        return [(label, fn) for label, fn in self.agency_ops(user, booking_id, agency_id) if label != "list"]

    def customer_ops(self, user, booking_id):
        return [
            ("cancel", lambda: self.isolate(lambda: bookings.cancel_booking(booking_id, user=user, db=self.db))),
            ("confirm-payment", lambda: self.isolate(lambda: bookings.confirm_payment(booking_id, user=user, db=self.db))),
            ("request-refund", lambda: self.isolate(lambda: bookings.request_refund(booking_id, user=user, db=self.db))),
            ("dispute", lambda: self.isolate(lambda: bookings.dispute_booking(booking_id, user=user, db=self.db))),
        ]

    def assert_denied(self, checks, detail):
        for label, fn in checks:
            with self.assertRaises(HTTPException, msg=label) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, 403, label)
            self.assertEqual(ctx.exception.detail, detail, label)


class ActiveAgencyBookingTests(BookingAuthorizationBase):
    def test_active_agency_lists_only_its_own_bookings(self):
        a = self.seed_agency("A")
        b = self.seed_agency("B")
        owner_a = self.agency_user(a.id)
        owner_b = self.agency_user(b.id)
        pkg_a = self.seed_package(a.id, title="A pkg")
        pkg_b = self.seed_package(b.id, title="B pkg")
        booking_a = self.seed_booking(pkg_a.id, owner_a.id)
        self.seed_booking(pkg_b.id, owner_b.id)

        listed = self.isolate(lambda: bookings.get_agency_booking_requests(a.id, user=owner_a, db=self.db))

        self.assertEqual([bkg.id for bkg in listed], [booking_a.id])

    def test_active_agency_accepts_and_rejects_own_bookings(self):
        a = self.seed_agency("A")
        owner = self.agency_user(a.id)
        pkg = self.seed_package(a.id)
        pending = self.seed_booking(pkg.id, owner.id, status="pending")
        to_reject = self.seed_booking(pkg.id, owner.id, status="pending")

        accepted = self.isolate(lambda: bookings.accept_booking(pending.id, a.id, user=owner, db=self.db))
        self.assertEqual(accepted.status, models.BookingStatus.ACCEPTED.value)
        self.assertIsNotNone(accepted.accepted_at)

        rejected = self.isolate(lambda: bookings.reject_booking(to_reject.id, a.id, user=owner, db=self.db))
        self.assertEqual(rejected.status, models.BookingStatus.REJECTED.value)
        self.assertIsNotNone(rejected.rejected_at)

    def test_active_agency_requests_info_and_sends_offers(self):
        a = self.seed_agency("A")
        owner = self.agency_user(a.id)
        pkg = self.seed_package(a.id, price=100.0)

        info_booking = self.seed_booking(pkg.id, owner.id, status="pending")
        informed = self.isolate(lambda: bookings.request_more_info(
            info_booking.id, a.id, schemas.BookingRequestMoreInfoRequest(message="Passport?"), user=owner, db=self.db))
        self.assertEqual(informed.more_info_message, "Passport?")

        priced = self.isolate(lambda: bookings.change_price(
            info_booking.id, a.id, schemas.BookingChangePriceRequest(offered_total_price=150.0, message="deal"), user=owner, db=self.db))
        self.assertEqual(priced.offered_total_price, 150.0)
        self.assertEqual(priced.status, models.BookingStatus.PAYMENT_PENDING.value)
        self.assertEqual(priced.payment_status, "awaiting_user_payment")
        self.assertIsNotNone(priced.offer_sent_at)

        offer_booking = self.seed_booking(pkg.id, owner.id, status="pending")
        offered = self.isolate(lambda: bookings.send_offer(
            offer_booking.id, a.id, schemas.BookingSendOfferRequest(offered_total_price=None, message="special"), user=owner, db=self.db))
        self.assertEqual(offered.offer_message, "special")
        self.assertEqual(offered.status, models.BookingStatus.PAYMENT_PENDING.value)
        self.assertEqual(offered.payment_status, "awaiting_user_payment")
        self.assertIsNotNone(offered.offer_sent_at)

    def test_active_agency_starts_and_completes_own_bookings(self):
        a = self.seed_agency("A")
        owner = self.agency_user(a.id)
        pkg = self.seed_package(a.id)
        confirmed = self.seed_booking(pkg.id, owner.id, status=models.BookingStatus.CONFIRMED.value)
        in_progress = self.seed_booking(pkg.id, owner.id, status=models.BookingStatus.IN_PROGRESS.value)

        started = self.isolate(lambda: bookings.start_booking(confirmed.id, a.id, user=owner, db=self.db))
        self.assertEqual(started.status, models.BookingStatus.IN_PROGRESS.value)

        completed = self.isolate(lambda: bookings.complete_booking(in_progress.id, a.id, user=owner, db=self.db))
        self.assertEqual(completed.status, models.BookingStatus.COMPLETED.value)


class NonActiveAgencyDeniedTests(BookingAuthorizationBase):
    def test_non_active_agencies_are_denied_all_operational_actions(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                agency = self.seed_agency("Inactive", status_value)
                owner = self.agency_user(agency.id)
                pkg = self.seed_package(agency.id)
                booking = self.seed_booking(pkg.id, owner.id, status="pending")

                self.assert_denied(self.agency_ops(owner, booking.id, agency.id), "Agency is not active")


class AgencyOwnershipIsolationTests(BookingAuthorizationBase):
    def test_agency_cannot_touch_another_agencys_booking(self):
        a = self.seed_agency("A")
        b = self.seed_agency("B")
        owner_a = self.agency_user(a.id)
        owner_b = self.agency_user(b.id)
        pkg_b = self.seed_package(b.id, title="B pkg")
        booking_b = self.seed_booking(pkg_b.id, owner_b.id, status="pending")

        self.assert_denied(
            self.agency_booking_ops(owner_a, booking_b.id, b.id),
            "Not allowed to modify this booking",
        )

    def test_client_supplied_agency_id_cannot_bypass_ownership(self):
        a = self.seed_agency("A")
        b = self.seed_agency("B")
        owner_a = self.agency_user(a.id)
        owner_b = self.agency_user(b.id)
        pkg_b = self.seed_package(b.id, title="B pkg")
        booking_b = self.seed_booking(pkg_b.id, owner_b.id, status="pending")

        for claimed in (b.id, 999999):
            with self.subTest(claimed_agency_id=claimed):
                with self.assertRaises(HTTPException) as ctx:
                    self.isolate(lambda: bookings.accept_booking(booking_b.id, claimed, user=owner_a, db=self.db))
                self.assertEqual(ctx.exception.status_code, 403)
                self.assertEqual(ctx.exception.detail, "Not allowed to modify this booking")

    def test_list_path_agency_id_is_ignored(self):
        a = self.seed_agency("A")
        b = self.seed_agency("B")
        owner_a = self.agency_user(a.id)
        owner_b = self.agency_user(b.id)
        pkg_a = self.seed_package(a.id, title="A pkg")
        pkg_b = self.seed_package(b.id, title="B pkg")
        booking_a = self.seed_booking(pkg_a.id, owner_a.id)
        self.seed_booking(pkg_b.id, owner_b.id)

        # Caller A requests "agency B" in the URL; only A's bookings are returned.
        listed = self.isolate(lambda: bookings.get_agency_booking_requests(b.id, user=owner_a, db=self.db))

        self.assertEqual([bkg.id for bkg in listed], [booking_a.id])

    def test_agency_without_link_is_denied(self):
        b = self.seed_agency("B")
        owner_b = self.agency_user(b.id)
        pkg_b = self.seed_package(b.id)
        booking_b = self.seed_booking(pkg_b.id, owner_b.id)
        orphan = self.seed_user("orphan@example.com", models.UserRole.AGENCY)

        self.assert_denied(self.agency_ops(orphan, booking_b.id, b.id), "Agency access required")

    def test_customer_is_denied_agency_operations(self):
        a = self.seed_agency("A")
        owner = self.agency_user(a.id)
        pkg = self.seed_package(a.id)
        booking = self.seed_booking(pkg.id, owner.id)
        customer = self.customer_user()

        self.assert_denied(self.agency_ops(customer, booking.id, a.id), "Agency access required")


class CustomerAccessTests(BookingAuthorizationBase):
    def test_customer_can_access_and_manage_own_bookings(self):
        a = self.seed_agency("A")
        pkg = self.seed_package(a.id)
        customer = self.customer_user("me@example.com")
        other = self.customer_user("other@example.com")
        mine = self.seed_booking(pkg.id, customer.id, status="pending")
        self.seed_booking(pkg.id, other.id, status="pending")

        listed = self.isolate(lambda: bookings.get_my_bookings(user=customer, db=self.db))
        self.assertEqual([b.id for b in listed], [mine.id])

        cancelled = self.isolate(lambda: bookings.cancel_booking(mine.id, user=customer, db=self.db))
        self.assertEqual(cancelled.status, models.BookingStatus.CANCELLED.value)

        refundable = self.seed_booking(pkg.id, customer.id, status="confirmed")
        refunded = self.isolate(lambda: bookings.request_refund(refundable.id, user=customer, db=self.db))
        self.assertEqual(refunded.status, models.BookingStatus.REFUND_REQUESTED.value)

        disputed = self.isolate(lambda: bookings.dispute_booking(refundable.id, user=customer, db=self.db))
        self.assertEqual(disputed.status, models.BookingStatus.DISPUTED.value)

    def test_customer_cannot_access_another_customers_booking(self):
        a = self.seed_agency("A")
        pkg = self.seed_package(a.id)
        intruder = self.customer_user("intruder@example.com")
        victim = self.customer_user("victim@example.com")
        victim_booking = self.seed_booking(pkg.id, victim.id, status="confirmed")

        self.assert_denied(self.customer_ops(intruder, victim_booking.id), "Not allowed")


class AdminCompatibilityTests(BookingAuthorizationBase):
    def test_admin_can_list_count_and_manage_bookings(self):
        a = self.seed_agency("A")
        owner = self.agency_user(a.id)
        pkg = self.seed_package(a.id)
        booking = self.seed_booking(pkg.id, owner.id, status="pending")
        admin = self.admin_user()

        all_bookings = self.isolate(lambda: bookings.get_bookings(user=admin, db=self.db))
        self.assertEqual([b.id for b in all_bookings], [booking.id])

        counted = self.isolate(lambda: bookings.count_bookings(user=admin, db=self.db))
        self.assertEqual(counted, {"total": 1})

        updated = self.isolate(lambda: bookings.admin_set_status(
            booking.id, schemas.BookingAdminSetStatusRequest(status="confirmed"), user=admin, db=self.db))
        self.assertEqual(updated.status, models.BookingStatus.CONFIRMED.value)

        deleted = self.isolate(lambda: bookings.delete_booking(booking.id, user=admin, db=self.db))
        self.assertEqual(deleted, {"message": "Booking deleted successfully"})

    def test_admin_still_denied_on_agency_only_routes(self):
        a = self.seed_agency("A")
        owner = self.agency_user(a.id)
        pkg = self.seed_package(a.id)
        booking = self.seed_booking(pkg.id, owner.id, status="pending")
        admin = self.admin_user()

        # Preserved behaviour: admins use the dedicated ``/admin/status`` route,
        # not the agency booking operations.
        for label, fn in (
            ("list", lambda: self.isolate(lambda: bookings.get_agency_booking_requests(a.id, user=admin, db=self.db))),
            ("accept", lambda: self.isolate(lambda: bookings.accept_booking(booking.id, a.id, user=admin, db=self.db))),
        ):
            with self.assertRaises(HTTPException, msg=label) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(ctx.exception.detail, "Agency access required")


class AuthenticationRequiredTests(BookingAuthorizationBase):
    def test_every_route_requires_authentication(self):
        for route in bookings.router.routes:
            with self.subTest(path=route.path):
                self.assertIn(deps.get_current_user, dependency_calls(route.dependant))


class BookingLifecyclePreservationTests(BookingAuthorizationBase):
    def test_status_transitions_are_guarded(self):
        a = self.seed_agency("A")
        owner = self.agency_user(a.id)
        pkg = self.seed_package(a.id)

        already_accepted = self.seed_booking(pkg.id, owner.id, status=models.BookingStatus.ACCEPTED.value)
        self.assertEqual(
            self.isolate(lambda: bookings.accept_booking(already_accepted.id, a.id, user=owner, db=self.db)).status,
            models.BookingStatus.ACCEPTED.value,
        )

        not_confirmed = self.seed_booking(pkg.id, owner.id, status="pending")
        self.assertEqual(
            self.isolate(lambda: bookings.start_booking(not_confirmed.id, a.id, user=owner, db=self.db)).status,
            "pending",
        )

        not_in_progress = self.seed_booking(pkg.id, owner.id, status="confirmed")
        self.assertEqual(
            self.isolate(lambda: bookings.complete_booking(not_in_progress.id, a.id, user=owner, db=self.db)).status,
            models.BookingStatus.CONFIRMED.value,
        )

    def test_change_price_rejects_non_positive_amounts(self):
        a = self.seed_agency("A")
        owner = self.agency_user(a.id)
        pkg = self.seed_package(a.id)
        booking = self.seed_booking(pkg.id, owner.id, status="pending")

        for amount in (0.0, -5.0):
            with self.subTest(amount=amount):
                with self.assertRaises(HTTPException) as ctx:
                    self.isolate(lambda: bookings.change_price(
                        booking.id, a.id, schemas.BookingChangePriceRequest(offered_total_price=amount), user=owner, db=self.db))
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertEqual(ctx.exception.detail, "Invalid price")


if __name__ == "__main__":
    unittest.main(verbosity=2)
