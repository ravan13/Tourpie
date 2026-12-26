"""Sprint 3.4 integration tests: full package management & booking lifecycle.

End-to-end (in-process) coverage of the Sprint 3 work, spanning the package
lifecycle, moderation, media/services, per-package availability, booking
capacity enforcement, payment initiation and cancellation. Each handler is
invoked directly against a real in-memory SQLite database (no hosted or
production connection), following the conventions of
``test_package_moderation_workflow.py`` and
``test_booking_capacity_enforcement.py``.

The canonical lifecycle exercised here:

1.  Agency creates a draft package.
2.  Agency submits it for review.
3.  Admin sees the pending package (non-admins do not).
4.  Admin approves or rejects it.
5.  Rejected agency sees the rejection reason.
6.  Agency edits and resubmits the package.
7.  Approved agency attaches package images (managed upload policy).
8.  Agency configures included / excluded services.
9.  Agency configures availability and capacity.
10. Public marketplace shows only eligible active packages.
11. Customer creates a booking.
12. Capacity rules prevent overbooking.
13. Payment initiation respects the same capacity.
14. Cancellation releases capacity according to the existing rules.

Authorization and data-privacy are asserted throughout.
"""

import datetime
import json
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
from app.routers import agencies, bookings, packages  # noqa: E402

PASSWORD = "StrongPass1"

# A fixed calendar day far in the future so lifecycle/expiry logic never
# interferes with the capacity or availability assertions.
TRAVEL_DAY = datetime.date(2027, 6, 15)
TRAVEL_DT = datetime.datetime(2027, 6, 15, 12, 0, tzinfo=datetime.timezone.utc)
OTHER_DAY = datetime.date(2027, 6, 20)
OTHER_DT = datetime.datetime(2027, 6, 20, 12, 0, tzinfo=datetime.timezone.utc)


class LifecycleBase(unittest.TestCase):
    """Shared in-memory database and direct-handler invocation helpers."""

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
    def seed_agency(self, status=models.AgencyStatus.ACTIVE.value, name="Agency"):
        self._seq += 1
        agency = models.Agency(
            name=f"{name} {self._seq}",
            contact_email=f"agency{self._seq}@example.com",
            status=status,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def seed_user(self, role, agency_id=None, email=None):
        self._seq += 1
        user = models.User(
            email=email or f"user{self._seq}@example.com",
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name=f"User {self._seq}",
            role=role,
            agency_id=agency_id,
            is_verified=True,
            is_email_verified=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def seed_agency_user(self, agency_id):
        return self.seed_user(models.UserRole.AGENCY, agency_id=agency_id)

    def seed_admin(self):
        return self.seed_user(models.UserRole.ADMIN)

    def seed_customer(self):
        return self.seed_user(models.UserRole.USER)

    # -- invocation / isolation -------------------------------------------
    def call(self, fn):
        """Run a direct handler call with no dirty ORM state.

        ``format_package`` rewrites stored JSON text columns into Python lists on
        the instances it serialises; expunging before and after each call keeps
        every operation isolated and each method independent.
        """
        self.db.expunge_all()
        try:
            return fn()
        finally:
            self.db.expunge_all()

    def assert_http(self, status_code, detail, fn):
        with self.assertRaises(HTTPException) as ctx:
            fn()
        self.assertEqual(ctx.exception.status_code, status_code)
        if detail is not None:
            self.assertEqual(ctx.exception.detail, detail)
        # Release any row lock / pending state left by the rejected attempt.
        self.db.rollback()
        return ctx.exception

    # -- package payload / lifecycle helpers ------------------------------
    def package_payload(self, actor, **extra):
        fields = dict(
            title="Sprint Tour",
            description="Lifecycle package",
            price=250.0,
            destination="Baku",
            duration_days=4,
            capacity=2,
            agency_id=actor.agency_id,
        )
        fields.update(extra)
        return schemas.PackageCreate(**fields)

    def create_package(self, actor, **extra):
        created = self.call(
            lambda: packages.create_package(
                self.package_payload(actor, **extra), user=actor, db=self.db
            )
        )
        return created.id

    def create_lambda(self, actor, **extra):
        payload = self.package_payload(actor, **extra)
        return lambda: packages.create_package(payload, user=actor, db=self.db)

    def submit(self, package_id, actor):
        return self.call(
            lambda: packages.submit_package_for_review(package_id, user=actor, db=self.db)
        )

    def submit_lambda(self, package_id, actor):
        return lambda: packages.submit_package_for_review(package_id, user=actor, db=self.db)

    def approve(self, package_id, actor):
        return self.call(lambda: packages.approve_package(package_id, user=actor, db=self.db))

    def approve_lambda(self, package_id, actor):
        return lambda: packages.approve_package(package_id, user=actor, db=self.db)

    def reject(self, package_id, actor, reason):
        body = schemas.PackageRejectRequest(reason=reason)
        return self.call(
            lambda: packages.reject_package(package_id, body, user=actor, db=self.db)
        )

    def moderation(self, package_id, actor):
        return self.call(
            lambda: packages.get_package_moderation(package_id, user=actor, db=self.db)
        )

    def moderation_lambda(self, package_id, actor):
        return lambda: packages.get_package_moderation(package_id, user=actor, db=self.db)

    def pending_lambda(self, actor):
        return lambda: packages.list_pending_packages(user=actor, db=self.db)

    def update_package(self, package_id, actor, status, **extra):
        agency_id = self.stored_package(package_id).agency_id
        payload = self.package_payload(actor, agency_id=agency_id, status=status, **extra)
        return self.call(
            lambda: packages.update_package(package_id, payload, user=actor, db=self.db)
        )

    def update_lambda(self, package_id, actor, status, **extra):
        agency_id = self.stored_package(package_id).agency_id
        payload = self.package_payload(actor, agency_id=agency_id, status=status, **extra)
        return lambda: packages.update_package(package_id, payload, user=actor, db=self.db)

    def delete_lambda(self, package_id, actor):
        return lambda: packages.delete_package(package_id, user=actor, db=self.db)

    def public_list(self):
        return self.call(lambda: packages.get_packages(db=self.db))

    def public_search(self, **kwargs):
        return self.call(lambda: packages.search_packages(db=self.db, **kwargs))

    # -- availability helpers ---------------------------------------------
    def upsert_availability(self, package_id, actor, day, is_blocked=None, capacity_override=None):
        body = schemas.PackageAvailabilityUpsertRequest(
            date=day.isoformat(), is_blocked=is_blocked, capacity_override=capacity_override
        )
        return self.call(
            lambda: packages.upsert_package_availability(package_id, body, user=actor, db=self.db)
        )

    def availability_lambda(self, package_id, actor, day, is_blocked=None, capacity_override=None):
        body = schemas.PackageAvailabilityUpsertRequest(
            date=day.isoformat(), is_blocked=is_blocked, capacity_override=capacity_override
        )
        return lambda: packages.upsert_package_availability(package_id, body, user=actor, db=self.db)

    def list_availability(self, package_id, actor, start=None, end=None):
        return self.call(
            lambda: packages.list_package_availability(
                package_id, start=start, end=end, user=actor, db=self.db
            )
        )

    def list_availability_lambda(self, package_id, actor, start=None, end=None):
        return lambda: packages.list_package_availability(
            package_id, start=start, end=end, user=actor, db=self.db
        )

    def delete_availability(self, package_id, actor, day):
        return self.call(
            lambda: packages.delete_package_availability(
                package_id, day.isoformat(), user=actor, db=self.db
            )
        )

    # -- booking helpers ---------------------------------------------------
    def _booking_create(self, package_id, people, travel_date):
        return schemas.BookingCreate(
            package_id=package_id,
            travel_date=travel_date,
            number_of_people=people,
            currency="USD",
        )

    def _payment_create(self, package_id, people, travel_date):
        return schemas.BookingPaymentInitiateRequest(
            package_id=package_id,
            travel_date=travel_date,
            number_of_people=people,
            currency="USD",
        )

    def book(self, package_id, user, people=1, travel_date=None):
        holder = {}

        def run():
            booking = bookings.create_booking(
                self._booking_create(package_id, people, travel_date or TRAVEL_DT),
                user=user,
                db=self.db,
            )
            holder["id"] = booking.id
            return booking

        self.call(run)
        return holder["id"]

    def book_lambda(self, package_id, user, people=1, travel_date=None):
        body = self._booking_create(package_id, people, travel_date or TRAVEL_DT)
        return lambda: bookings.create_booking(body, user=user, db=self.db)

    def initiate(self, package_id, user, people=1, travel_date=None):
        holder = {}

        def run():
            response = bookings.initiate_payment(
                self._payment_create(package_id, people, travel_date or TRAVEL_DT),
                user=user,
                db=self.db,
            )
            holder["booking_id"] = response.booking.id
            holder["payment_url"] = response.payment_url
            return response

        self.call(run)
        return holder

    def initiate_lambda(self, package_id, user, people=1, travel_date=None):
        body = self._payment_create(package_id, people, travel_date or TRAVEL_DT)
        return lambda: bookings.initiate_payment(body, user=user, db=self.db)

    def cancel(self, booking_id, user):
        return self.call(lambda: bookings.cancel_booking(booking_id, user=user, db=self.db))

    # -- raw readers -------------------------------------------------------
    def stored_package(self, package_id):
        return self.db.query(models.Package).filter(models.Package.id == package_id).first()

    def stored_status(self, package_id):
        pkg = self.stored_package(package_id)
        return pkg.status if pkg is not None else None

    def stored_field(self, package_id, field):
        pkg = self.stored_package(package_id)
        return getattr(pkg, field, None) if pkg is not None else None

    def stored_list(self, package_id, field):
        raw = self.stored_field(package_id, field)
        if not raw:
            return []
        if isinstance(raw, list):
            return raw
        return json.loads(raw)

    def consumed(self, package_id, day):
        """Sum of people on live bookings for a package/day (mirror of the rule)."""
        rows = (
            self.db.query(models.Booking)
            .filter(models.Booking.package_id == package_id)
            .all()
        )
        total = 0
        for booking in rows:
            if booking.travel_date and booking.travel_date.date() != day:
                continue
            if (booking.status or "").lower() in ("cancelled", "rejected", "refunded"):
                continue
            total += booking.number_of_people or 0
        return total


class FullLifecycleIntegrationTests(LifecycleBase):
    """The 14-step lifecycle in one continuous, in-process flow."""

    def test_full_lifecycle(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        other_agency = self.seed_agency()
        other_user = self.seed_agency_user(other_agency.id)
        admin = self.seed_admin()
        customer = self.seed_customer()

        # 1. Agency creates a draft package (agency status is forced to draft).
        package_id = self.create_package(agency_user, title="Caspian Discovery", status="active")
        self.assertEqual(self.stored_status(package_id), "draft")
        self.assertEqual(self.stored_package(package_id).agency_id, agency.id)
        # A draft is not publicly visible.
        self.assertEqual([p.id for p in self.public_list()], [])

        # 2. Agency submits it for review.
        self.submit(package_id, agency_user)
        self.assertEqual(self.stored_status(package_id), "pending")

        # 3. Admin sees the pending package; a non-admin cannot list the queue.
        pending = self.call(lambda: packages.list_pending_packages(user=admin, db=self.db))
        self.assertEqual([p.id for p in pending], [package_id])
        self.assert_http(403, "Admin access required", self.pending_lambda(agency_user))
        self.assert_http(403, "Admin access required", self.pending_lambda(customer))

        # 4. Admin rejects it with a mandatory reason.
        self.reject(package_id, admin, "Cover image is missing")
        self.assertEqual(self.stored_status(package_id), "rejected")

        # 5. The rejected agency sees the rejection reason.
        info = self.moderation(package_id, agency_user)
        self.assertEqual(info.rejection_reason, "Cover image is missing")
        self.assertEqual(info.status, "rejected")
        self.assertIsNotNone(info.rejected_at)

        # 6. Agency edits then resubmits the package.
        self.update_package(package_id, agency_user, status="rejected", description="Fixed copy")
        self.assertEqual(self.stored_field(package_id, "description"), "Fixed copy")
        self.submit(package_id, agency_user)
        self.assertEqual(self.stored_status(package_id), "pending")

        # 4b. Admin approves -> active.
        self.approve(package_id, admin)
        self.assertEqual(self.stored_status(package_id), "active")

        # 7. Approved agency attaches package images (managed upload policy).
        cover_key = f"uploads/packages/{agency.id}/cover.jpg"
        gallery_key = f"uploads/packages/{agency.id}/gallery-1.jpg"
        self.update_package(
            package_id, agency_user, status="active",
            image_url=cover_key, images=[cover_key, gallery_key],
        )
        self.assertEqual(self.stored_field(package_id, "image_url"), cover_key)
        self.assertEqual(
            self.stored_list(package_id, "images"), [cover_key, gallery_key]
        )

        # 8. Agency configures included / excluded services (images preserved).
        self.update_package(
            package_id, agency_user, status="active",
            image_url=cover_key, images=[cover_key, gallery_key],
            included_services=["Breakfast", "Airport transfer"],
            excluded_services=["Visa fee", "Travel insurance"],
        )
        self.assertEqual(
            self.stored_list(package_id, "included_services"),
            ["Breakfast", "Airport transfer"],
        )
        self.assertEqual(
            self.stored_list(package_id, "excluded_services"),
            ["Visa fee", "Travel insurance"],
        )
        self.assertEqual(self.stored_field(package_id, "image_url"), cover_key)

        # 9. Agency configures availability and capacity.
        row = self.upsert_availability(
            package_id, agency_user, TRAVEL_DAY, is_blocked=False, capacity_override=2
        )
        self.assertEqual(row.package_id, package_id)
        self.assertEqual(row.capacity_override, 2)
        listed = self.list_availability(package_id, agency_user)
        self.assertEqual([entry.date for entry in listed], [TRAVEL_DAY])
        # A blocked day is recorded and rejected for booking.
        self.upsert_availability(package_id, agency_user, OTHER_DAY, is_blocked=True)

        # 10. Public marketplace shows the eligible active package.
        public_ids = [p.id for p in self.public_list()]
        self.assertIn(package_id, public_ids)

        # 11. Customer creates a booking (2 seats on the configured day).
        booking_id = self.book(package_id, customer, people=2)
        self.assertEqual(self.consumed(package_id, TRAVEL_DAY), 2)

        # 12. Capacity prevents overbooking.
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            self.book_lambda(package_id, customer, people=1),
        )
        # A blocked day never accepts a booking.
        self.assert_http(
            400,
            "Selected date is not available",
            self.book_lambda(package_id, customer, people=1, travel_date=OTHER_DT),
        )

        # 13. Payment initiation respects the same capacity.
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            self.initiate_lambda(package_id, customer, people=1),
        )

        # 14. Cancellation releases capacity (cancelled bookings stop consuming).
        self.cancel(booking_id, customer)
        self.assertEqual(self.consumed(package_id, TRAVEL_DAY), 0)
        payment = self.initiate(package_id, customer, people=2)
        self.assertIn("payment_url", payment)
        self.assertEqual(self.consumed(package_id, TRAVEL_DAY), 2)


class ModerationQueueAuthorizationTests(LifecycleBase):
    """Only admins may moderate; only owners may read moderation outcomes."""

    def test_agency_cannot_approve_or_reject_its_own_package(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        package_id = self.create_package(agency_user)
        self.submit(package_id, agency_user)

        self.assert_http(403, "Admin access required", self.approve_lambda(package_id, agency_user))
        self.assert_http(
            403,
            "Admin access required",
            lambda: packages.reject_package(
                package_id, schemas.PackageRejectRequest(reason="no"), user=agency_user, db=self.db
            ),
        )
        self.assertEqual(self.stored_status(package_id), "pending")

    def test_customer_cannot_moderate(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        customer = self.seed_customer()
        package_id = self.create_package(agency_user)
        self.submit(package_id, agency_user)
        self.assert_http(403, "Admin access required", self.approve_lambda(package_id, customer))
        self.assert_http(403, "Admin access required", self.pending_lambda(customer))

    def test_only_owner_or_admin_can_read_rejection_reason(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        other_agency = self.seed_agency()
        other_user = self.seed_agency_user(other_agency.id)
        admin = self.seed_admin()
        customer = self.seed_customer()

        package_id = self.create_package(agency_user)
        self.submit(package_id, agency_user)
        self.reject(package_id, admin, "Needs better photos")

        self.assertEqual(self.moderation(package_id, agency_user).rejection_reason, "Needs better photos")
        self.assertEqual(self.moderation(package_id, admin).rejection_reason, "Needs better photos")
        self.assert_http(403, "Not allowed", self.moderation_lambda(package_id, other_user))
        self.assert_http(403, "Agency access required", self.moderation_lambda(package_id, customer))


class CrossAgencyIsolationTests(LifecycleBase):
    """No agency may act on another agency's packages or operational data."""

    def test_cannot_modify_another_agencys_package(self):
        agency_a = self.seed_agency()
        user_a = self.seed_agency_user(agency_a.id)
        agency_b = self.seed_agency()
        user_b = self.seed_agency_user(agency_b.id)

        package_id = self.create_package(user_a, title="Owned by A")

        self.assert_http(403, "Not allowed", self.update_lambda(package_id, user_b, status="draft"))
        self.assert_http(403, "Not allowed", self.submit_lambda(package_id, user_b))
        self.assert_http(403, "Not allowed", self.delete_lambda(package_id, user_b))
        # The owner is unaffected.
        self.assertEqual(self.stored_status(package_id), "draft")

    def test_cannot_touch_another_agencys_availability(self):
        agency_a = self.seed_agency()
        user_a = self.seed_agency_user(agency_a.id)
        agency_b = self.seed_agency()
        user_b = self.seed_agency_user(agency_b.id)

        package_id = self.create_package(user_a)
        self.assert_http(
            403,
            "Not allowed",
            self.availability_lambda(package_id, user_b, TRAVEL_DAY, capacity_override=5),
        )
        self.assert_http(403, "Not allowed", self.list_availability_lambda(package_id, user_b))

    def test_customer_cannot_manage_packages_or_availability(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        customer = self.seed_customer()
        package_id = self.create_package(agency_user)

        self.assert_http(
            403, "Agency access required", self.create_lambda(customer, agency_id=agency.id)
        )
        self.assert_http(403, "Agency access required", self.update_lambda(package_id, customer, status="draft"))
        self.assert_http(
            403, "Agency access required", self.availability_lambda(package_id, customer, TRAVEL_DAY)
        )
        self.assert_http(403, "Agency access required", self.list_availability_lambda(package_id, customer))

    def test_suspended_agency_cannot_manage_packages(self):
        agency = self.seed_agency(status=models.AgencyStatus.SUSPENDED.value)
        agency_user = self.seed_agency_user(agency.id)
        self.assert_http(403, "Agency is not active", self.create_lambda(agency_user))


class ImagePolicyTests(LifecycleBase):
    """Package image references are restricted to managed or safe URLs."""

    def test_accepts_managed_key_and_external_https_url(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        key = f"uploads/packages/{agency.id}/cover.jpg"
        package_id = self.create_package(
            agency_user, image_url=key, images=["https://cdn.example.com/a.jpg"]
        )
        self.assertEqual(self.stored_field(package_id, "image_url"), key)

    def test_rejects_unsafe_schemes(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        self.assert_http(
            400,
            "Package image data URLs are not allowed",
            self.create_lambda(agency_user, image_url="data:image/png;base64,AAAA"),
        )
        for bad in ("javascript:alert(1)", "file:///etc/passwd", "vbscript:msgbox"):
            with self.subTest(url=bad):
                self.assert_http(
                    400, "Unsafe package image URL", self.create_lambda(agency_user, image_url=bad)
                )

    def test_rejects_unmanaged_relative_path(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        self.assert_http(
            400,
            "Invalid package image URL",
            self.create_lambda(agency_user, image_url="images/cover.jpg"),
        )

    def test_rejects_cross_agency_managed_key(self):
        agency_a = self.seed_agency()
        user_a = self.seed_agency_user(agency_a.id)
        agency_b = self.seed_agency()
        key = f"uploads/packages/{agency_b.id}/secret.jpg"
        self.assert_http(
            403,
            "Cannot attach another agency's image",
            self.create_lambda(user_a, image_url=key),
        )
        # The same key in the gallery list is rejected too.
        self.assert_http(
            403,
            "Cannot attach another agency's image",
            self.create_lambda(user_a, images=[key]),
        )


class ServiceListValidationTests(LifecycleBase):
    """Included / excluded services are stored and bounded."""

    def test_services_round_trip(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        package_id = self.create_package(
            agency_user,
            included_services=["Breakfast", "Wi-Fi"],
            excluded_services=["Flights"],
        )
        self.assertEqual(self.stored_list(package_id, "included_services"), ["Breakfast", "Wi-Fi"])
        self.assertEqual(self.stored_list(package_id, "excluded_services"), ["Flights"])

    def test_too_many_items_rejected(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        too_many = [f"item-{i}" for i in range(packages.PACKAGE_SERVICE_ITEMS_MAX + 1)]
        self.assert_http(
            400,
            "Too many included_services items",
            self.create_lambda(agency_user, included_services=too_many),
        )

    def test_overlong_item_rejected(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        long_item = "x" * (packages.PACKAGE_SERVICE_ITEM_MAX_LENGTH + 1)
        self.assert_http(
            400,
            "excluded_services item is too long",
            self.create_lambda(agency_user, excluded_services=[long_item]),
        )


class RejectionPrivacyTests(LifecycleBase):
    """A rejection reason must never leak through public responses."""

    def test_public_package_schema_has_no_rejection_reason(self):
        self.assertNotIn("rejection_reason", schemas.Package.model_fields)
        self.assertNotIn("moderation_reason", schemas.Package.model_fields)

    def test_rejected_package_absent_from_public_list(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        admin = self.seed_admin()
        package_id = self.create_package(agency_user)
        self.submit(package_id, agency_user)
        self.reject(package_id, admin, "Policy violation")
        self.assertNotIn(package_id, [p.id for p in self.public_list()])
        self.assertNotIn(package_id, [p.id for p in self.public_search()])
        # No public result carries a rejection reason attribute.
        for pkg in self.public_list():
            self.assertFalse(hasattr(pkg, "rejection_reason"))


class PublicMarketplaceVisibilityTests(LifecycleBase):
    """Only active packages of active agencies reach the public marketplace."""

    def test_only_eligible_active_packages_are_public(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)

        draft_id = self.create_package(agency_user, title="Draft")
        pending_id = self.create_package(agency_user, title="Pending")
        self.submit(pending_id, agency_user)
        active_id = self.create_package(agency_user, title="Active")
        self.submit(active_id, agency_user)
        self.approve(active_id, self.seed_admin())

        public_ids = [p.id for p in self.public_list()]
        self.assertIn(active_id, public_ids)
        self.assertNotIn(draft_id, public_ids)
        self.assertNotIn(pending_id, public_ids)

    def test_active_package_of_suspended_agency_is_hidden(self):
        self.seed_admin()
        admin = self.seed_admin()
        suspended = self.seed_agency(status=models.AgencyStatus.SUSPENDED.value)
        package_id = self.create_package(admin, agency_id=suspended.id, status="active")
        self.assertEqual(self.stored_status(package_id), "active")
        self.assertNotIn(package_id, [p.id for p in self.public_list()])


class AvailabilityEndpointTests(LifecycleBase):
    """Package availability CRUD and its validation/authorization rules."""

    def test_upsert_update_and_delete(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        package_id = self.create_package(agency_user)

        created = self.upsert_availability(package_id, agency_user, TRAVEL_DAY, capacity_override=3)
        self.assertEqual(created.capacity_override, 3)
        # Upsert updates the same row rather than inserting a second one.
        updated = self.upsert_availability(
            package_id, agency_user, TRAVEL_DAY, is_blocked=True, capacity_override=1
        )
        self.assertEqual(updated.id, created.id)
        self.assertTrue(updated.is_blocked)
        self.assertEqual(updated.capacity_override, 1)
        self.assertEqual(
            self.db.query(models.PackageAvailability)
            .filter(models.PackageAvailability.package_id == package_id)
            .count(),
            1,
        )
        self.delete_availability(package_id, agency_user, TRAVEL_DAY)
        self.assertEqual(self.list_availability(package_id, agency_user), [])

    def test_rejects_invalid_date_and_capacity(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        package_id = self.create_package(agency_user)

        bad_date = schemas.PackageAvailabilityUpsertRequest(date="not-a-date")
        self.assert_http(
            400,
            "Invalid date",
            lambda: packages.upsert_package_availability(package_id, bad_date, user=agency_user, db=self.db),
        )
        negative = schemas.PackageAvailabilityUpsertRequest(
            date=TRAVEL_DAY.isoformat(), capacity_override=-1
        )
        self.assert_http(
            400,
            "Capacity override cannot be negative",
            lambda: packages.upsert_package_availability(package_id, negative, user=agency_user, db=self.db),
        )

    def test_delete_missing_entry_is_404(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        package_id = self.create_package(agency_user)
        self.assert_http(
            404,
            "Availability entry not found",
            lambda: packages.delete_package_availability(
                package_id, TRAVEL_DAY.isoformat(), user=agency_user, db=self.db
            ),
        )


class BookingCapacityIntegrationTests(LifecycleBase):
    """Capacity is enforced consistently and released on cancellation."""

    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency()
        self.agency_user = self.seed_agency_user(self.agency.id)
        self.admin = self.seed_admin()
        self.customer = self.seed_customer()
        self.package_id = self.create_package(self.agency_user, capacity=2)
        self.submit(self.package_id, self.agency_user)
        self.approve(self.package_id, self.admin)

    def test_cancelled_booking_releases_capacity(self):
        first = self.book(self.package_id, self.customer, people=2)
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            self.book_lambda(self.package_id, self.customer, people=1),
        )
        self.cancel(first, self.customer)
        # Capacity is available again after cancellation.
        self.book(self.package_id, self.customer, people=2)
        self.assertEqual(self.consumed(self.package_id, TRAVEL_DAY), 2)

    def test_payment_and_booking_share_the_same_capacity(self):
        self.book(self.package_id, self.customer, people=2)
        self.assert_http(
            400,
            "Not enough availability for the selected date",
            self.initiate_lambda(self.package_id, self.customer, people=1),
        )

    def test_package_must_be_active_to_book(self):
        draft_id = self.create_package(self.agency_user, title="Not published")
        self.assert_http(
            400, "Package is not bookable", self.book_lambda(draft_id, self.customer)
        )

    def test_non_positive_quantity_rejected(self):
        self.assert_http(
            400, "Invalid number of people",
            self.book_lambda(self.package_id, self.customer, people=0),
        )


class AgencyAvailabilityUnchangedTests(LifecycleBase):
    """AgencyAvailability keeps working and stays independent of booking capacity."""

    def test_agency_availability_crud_still_works(self):
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        body = schemas.AgencyAvailabilityUpsertRequest(
            date=TRAVEL_DAY.isoformat(), is_blocked=True, capacity_override=4
        )
        row = self.call(
            lambda: agencies.upsert_availability(agency.id, body, db=self.db, user=agency_user)
        )
        self.assertTrue(row.is_blocked)
        self.assertEqual(row.capacity_override, 4)
        listed = self.call(
            lambda: agencies.list_availability(agency.id, start=TRAVEL_DAY.isoformat(),
                                                end=TRAVEL_DAY.isoformat(), db=self.db, user=agency_user)
        )
        self.assertEqual([entry.date for entry in listed], [TRAVEL_DAY])
        self.call(
            lambda: agencies.delete_availability(
                agency.id, TRAVEL_DAY.isoformat(), db=self.db, user=agency_user
            )
        )
        remaining = self.call(
            lambda: agencies.list_availability(agency.id, start=TRAVEL_DAY.isoformat(),
                                                end=TRAVEL_DAY.isoformat(), db=self.db, user=agency_user)
        )
        self.assertEqual(remaining, [])

    def test_blocked_agency_availability_does_not_block_package_booking(self):
        # Agency-wide availability is a separate concern; booking capacity is
        # resolved from PackageAvailability only, so a blocked agency day must
        # not reject a package booking.
        agency = self.seed_agency()
        agency_user = self.seed_agency_user(agency.id)
        customer = self.seed_customer()
        admin = self.seed_admin()

        body = schemas.AgencyAvailabilityUpsertRequest(date=TRAVEL_DAY.isoformat(), is_blocked=True)
        self.call(lambda: agencies.upsert_availability(agency.id, body, db=self.db, user=agency_user))

        package_id = self.create_package(agency_user, capacity=5)
        self.submit(package_id, agency_user)
        self.approve(package_id, admin)
        booking_id = self.book(package_id, customer, people=1)
        self.assertIsNotNone(booking_id)


if __name__ == "__main__":
    unittest.main()
