"""P1 (Sprint 2) regression tests for application-layer delete safety.

These tests pin the referential-integrity application changes described in
``docs/REFERENTIAL_INTEGRITY_POLICY.md``:

  * §5 — ``packages.delete_package`` archives a package that anchors business
    history (bookings or reviews) and only physically deletes a history-free one;
  * §6 — ``bookings.delete_booking`` soft-deletes (``cancelled``) instead of
    removing the financial record;
  * §7 / §12 — ``trip_marketplace.delete_trip_request`` archives the request,
    removes only the disposable agency-matching scaffolding, and retains its
    offers, trip bookings, reviews, offer messages and comparisons;
  * §12 — the response schemas tolerate a cleared actor / uploader / confirmer.

A real in-memory SQLite database is used (no hosted/production connection) and
the router handlers are invoked directly in-process.
"""

import datetime
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import bookings, packages, trip_marketplace  # noqa: E402

PASSWORD = "StrongPass1"
_BASE_TIME = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


class DeleteSafetyBase(unittest.TestCase):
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

    def isolate(self, fn):
        """Run ``fn`` without leaking ORM state (mirrors the existing test harness)."""
        self.db.expunge_all()
        try:
            return fn()
        finally:
            self.db.expunge_all()

    # -- fixtures ---------------------------------------------------------
    def _next(self):
        self._seq += 1
        return self._seq

    def seed_user(self, role, email=None, agency_id=None):
        seq = self._next()
        user = models.User(
            email=email or f"user{seq}@example.com",
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name=f"User {seq}",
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
        seq = self._next()
        agency = models.Agency(
            name=f"{name} {seq}",
            contact_email=f"agency{seq}@example.com",
            status=status,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def seed_package(self, agency_id, title="Package", status="active"):
        seq = self._next()
        pkg = models.Package(
            title=f"{title} {seq}",
            description="d",
            price=100.0,
            status=status,
            destination="Baku",
            duration_days=3,
            capacity=2,
            agency_id=agency_id,
        )
        self.db.add(pkg)
        self.db.commit()
        self.db.refresh(pkg)
        return pkg

    def seed_booking(self, package_id, user_id, status="pending"):
        booking = models.Booking(
            user_id=user_id,
            package_id=package_id,
            status=status,
            total_price=100.0,
            currency="USD",
            number_of_people=1,
        )
        self.db.add(booking)
        self.db.commit()
        self.db.refresh(booking)
        return booking

    def seed_review(self, package_id, user_id, rating=5):
        review = models.Review(
            user_id=user_id,
            package_id=package_id,
            rating=rating,
            comment="great",
        )
        self.db.add(review)
        self.db.commit()
        self.db.refresh(review)
        return review

    def seed_status_log(self, package_id, new_status="active", old_status=None, changed_by_user_id=None):
        log = models.PackageStatusLog(
            package_id=package_id,
            old_status=old_status,
            new_status=new_status,
            reason="seed",
            changed_by_user_id=changed_by_user_id,
        )
        self.db.add(log)
        self.db.commit()
        self.db.refresh(log)
        return log

    def seed_trip_request(self, user_id, status=models.TripRequestStatus.DRAFT):
        seq = self._next()
        req = models.TripRequest(
            request_code=f"TPR-{seq:05d}",
            user_id=user_id,
            destination="Baku",
            status=status,
            ideal_budget=1000.0,
            budget_currency="USD",
        )
        self.db.add(req)
        self.db.commit()
        self.db.refresh(req)
        return req

    def seed_offer(self, request_id, agency_id, created_by_user_id):
        offer = models.TripOffer(
            trip_request_id=request_id,
            agency_id=agency_id,
            created_by_user_id=created_by_user_id,
            currency="USD",
            price=500.0,
            total_price=500.0,
            status=models.TripOfferStatus.SUBMITTED,
        )
        self.db.add(offer)
        self.db.commit()
        self.db.refresh(offer)
        return offer

    def seed_trip_booking(self, request_id, offer_id, user_id, agency_id):
        seq = self._next()
        booking = models.TripBooking(
            booking_code=f"TPB-{seq:05d}",
            trip_request_id=request_id,
            trip_offer_id=offer_id,
            user_id=user_id,
            agency_id=agency_id,
            status=models.TripBookingStatus.CONFIRMED,
        )
        self.db.add(booking)
        self.db.commit()
        self.db.refresh(booking)
        return booking

    def seed_match(self, request_id, agency_id, status="pending"):
        match = models.TripRequestAgencyMatch(
            trip_request_id=request_id,
            agency_id=agency_id,
            status=status,
        )
        self.db.add(match)
        self.db.commit()
        self.db.refresh(match)
        return match


class PackageDeleteSafetyTests(DeleteSafetyBase):
    def test_package_with_booking_is_archived_not_deleted(self):
        agency = self.seed_agency("Active")
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        customer = self.seed_user(models.UserRole.USER)
        pkg = self.seed_package(agency.id)
        booking = self.seed_booking(pkg.id, customer.id)

        result = self.isolate(lambda: packages.delete_package(pkg.id, user=owner, db=self.db))

        self.assertEqual(result, {"message": "Package archived successfully", "archived": True})
        stored = self.db.query(models.Package).filter(models.Package.id == pkg.id).first()
        self.assertIsNotNone(stored, "package row must be retained (archived, not deleted)")
        self.assertEqual(stored.status, "archived")
        self.assertIsNotNone(stored.archived_at)
        # History-critical child survives.
        self.assertIsNotNone(self.db.query(models.Booking).filter(models.Booking.id == booking.id).first())

    def test_package_with_review_is_archived_not_deleted(self):
        agency = self.seed_agency("Active")
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        customer = self.seed_user(models.UserRole.USER)
        pkg = self.seed_package(agency.id)
        self.seed_review(pkg.id, customer.id)

        result = self.isolate(lambda: packages.delete_package(pkg.id, user=owner, db=self.db))

        self.assertEqual(result.get("archived"), True)
        stored = self.db.query(models.Package).filter(models.Package.id == pkg.id).first()
        self.assertIsNotNone(stored)
        self.assertEqual(stored.status, "archived")

    def test_package_with_status_log_is_archived_not_deleted(self):
        # M1 regression: a package that anchors only an audit-trail status log
        # (no booking, no review) must still be archived, never physically deleted,
        # so the RESTRICT-protected ``package_status_logs`` rows are never orphaned.
        agency = self.seed_agency("Active")
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        pkg = self.seed_package(agency.id)
        log = self.seed_status_log(pkg.id, new_status="active", changed_by_user_id=owner.id)

        result = self.isolate(lambda: packages.delete_package(pkg.id, user=owner, db=self.db))

        self.assertEqual(result, {"message": "Package archived successfully", "archived": True})
        stored = self.db.query(models.Package).filter(models.Package.id == pkg.id).first()
        self.assertIsNotNone(stored, "package row must be retained (archived, not deleted)")
        self.assertEqual(stored.status, "archived")
        self.assertIsNotNone(stored.archived_at)
        # The status-log audit entry survives.
        self.assertIsNotNone(
            self.db.query(models.PackageStatusLog).filter(models.PackageStatusLog.id == log.id).first()
        )

    def test_package_without_history_is_deleted(self):
        agency = self.seed_agency("Active")
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        pkg = self.seed_package(agency.id)

        result = self.isolate(lambda: packages.delete_package(pkg.id, user=owner, db=self.db))

        self.assertEqual(result, {"message": "Package deleted successfully"})
        self.assertIsNone(self.db.query(models.Package).filter(models.Package.id == pkg.id).first())

    def test_archiving_preserves_ownership_checks(self):
        a = self.seed_agency("A")
        b = self.seed_agency("B")
        owner_a = self.seed_user(models.UserRole.AGENCY, agency_id=a.id)
        customer = self.seed_user(models.UserRole.USER)
        pkg_b = self.seed_package(b.id)
        self.seed_booking(pkg_b.id, customer.id)  # history exists -> would archive

        with self.assertRaises(HTTPException) as ctx:
            self.isolate(lambda: packages.delete_package(pkg_b.id, user=owner_a, db=self.db))

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Not allowed")
        # The denied package is untouched (no archive, no delete).
        stored = self.db.query(models.Package).filter(models.Package.id == pkg_b.id).first()
        self.assertEqual(stored.status, "active")


class BookingDeleteSafetyTests(DeleteSafetyBase):
    def test_booking_delete_soft_deletes_and_retains_row(self):
        agency = self.seed_agency("A")
        customer = self.seed_user(models.UserRole.USER)
        admin = self.seed_user(models.UserRole.ADMIN)
        pkg = self.seed_package(agency.id)
        booking = self.seed_booking(pkg.id, customer.id, status="pending")

        result = self.isolate(lambda: bookings.delete_booking(booking.id, user=admin, db=self.db))

        self.assertEqual(result, {"message": "Booking deleted successfully"})
        stored = self.db.query(models.Booking).filter(models.Booking.id == booking.id).first()
        self.assertIsNotNone(stored, "booking row must be retained (soft delete)")
        self.assertEqual(stored.status, models.BookingStatus.CANCELLED.value)

    def test_booking_delete_requires_admin(self):
        agency = self.seed_agency("A")
        customer = self.seed_user(models.UserRole.USER)
        pkg = self.seed_package(agency.id)
        booking = self.seed_booking(pkg.id, customer.id, status="pending")

        with self.assertRaises(HTTPException) as ctx:
            self.isolate(lambda: bookings.delete_booking(booking.id, user=customer, db=self.db))

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Admin access required")
        stored = self.db.query(models.Booking).filter(models.Booking.id == booking.id).first()
        self.assertEqual(stored.status, "pending")


class TripRequestDeleteSafetyTests(DeleteSafetyBase):
    def _world(self, request_status=models.TripRequestStatus.DRAFT):
        customer = self.seed_user(models.UserRole.USER)
        agency = self.seed_agency("World")
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        req = self.seed_trip_request(customer.id, status=request_status)
        offer = self.seed_offer(req.id, agency.id, owner.id)
        booking = self.seed_trip_booking(req.id, offer.id, customer.id, agency.id)
        match = self.seed_match(req.id, agency.id)
        return customer, agency, owner, req, offer, booking, match

    def test_delete_archives_request_and_retains_children(self):
        customer, agency, owner, req, offer, booking, match = self._world()

        result = self.isolate(
            lambda: trip_marketplace.delete_trip_request(req.id, db=self.db, user=customer, _={})
        )

        self.assertEqual(result, {"deleted": True, "archived": True})

        stored = self.db.query(models.TripRequest).filter(models.TripRequest.id == req.id).first()
        self.assertIsNotNone(stored, "trip request must be retained (archived, not deleted)")
        self.assertEqual(getattr(stored.status, "value", stored.status), "archived")
        self.assertIsNotNone(stored.archived_at)

        # Business / dispute children are retained.
        self.assertIsNotNone(self.db.query(models.TripOffer).filter(models.TripOffer.id == offer.id).first())
        self.assertIsNotNone(
            self.db.query(models.TripBooking).filter(models.TripBooking.id == booking.id).first()
        )

        # Only the disposable agency-matching scaffolding is removed.
        self.assertIsNone(
            self.db.query(models.TripRequestAgencyMatch)
            .filter(models.TripRequestAgencyMatch.id == match.id)
            .first()
        )

    def test_delete_rejects_non_owner(self):
        customer, agency, owner, req, offer, booking, match = self._world()
        intruder = self.seed_user(models.UserRole.USER)

        with self.assertRaises(HTTPException) as ctx:
            self.isolate(
                lambda: trip_marketplace.delete_trip_request(req.id, db=self.db, user=intruder, _={})
            )

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Not allowed")
        stored = self.db.query(models.TripRequest).filter(models.TripRequest.id == req.id).first()
        self.assertEqual(getattr(stored.status, "value", stored.status), "draft")
        self.assertIsNotNone(
            self.db.query(models.TripOffer).filter(models.TripOffer.id == offer.id).first()
        )

    def test_delete_rejects_request_with_live_status(self):
        customer, agency, owner, req, offer, booking, match = self._world(
            request_status=models.TripRequestStatus.RECEIVING_OFFERS
        )

        with self.assertRaises(HTTPException) as ctx:
            self.isolate(
                lambda: trip_marketplace.delete_trip_request(req.id, db=self.db, user=customer, _={})
            )

        self.assertEqual(ctx.exception.status_code, 400)
        stored = self.db.query(models.TripRequest).filter(models.TripRequest.id == req.id).first()
        self.assertEqual(getattr(stored.status, "value", stored.status), "receiving_offers")


class NullableActorSerializationTests(unittest.TestCase):
    def test_document_tolerates_null_uploader(self):
        doc = types.SimpleNamespace(
            id=1,
            booking_id=2,
            uploader_user_id=None,
            uploader_display_name=None,
            document_type="voucher",
            filename=None,
            file_url="https://example.com/f.pdf",
            status="uploaded",
            note=None,
            created_at=_BASE_TIME,
            viewed_at=None,
            reviewed_at=None,
        )
        validated = schemas.TripBookingDocument.model_validate(doc)
        self.assertIsNone(validated.uploader_user_id)
        self.assertIsNone(validated.uploader_display_name)

    def test_message_tolerates_null_sender(self):
        msg = types.SimpleNamespace(
            id=1,
            booking_id=2,
            sender_role="user",
            sender_user_id=None,
            sender_display_name=None,
            content="hello",
            attachment_url=None,
            is_read=False,
            created_at=_BASE_TIME,
        )
        validated = schemas.TripBookingMessage.model_validate(msg)
        self.assertIsNone(validated.sender_user_id)

    def test_review_tolerates_null_author(self):
        review = types.SimpleNamespace(
            id=1,
            booking_id=2,
            trip_request_id=3,
            user_id=None,
            agency_id=4,
            rating=5,
            comment=None,
            photos=None,
            trip_story=None,
            agency_response=None,
            agency_response_at=None,
            is_hidden=False,
            created_at=_BASE_TIME,
            user_display_name=None,
        )
        validated = schemas.TripBookingReview.model_validate(review)
        self.assertIsNone(validated.user_id)

    def test_payment_tolerates_null_confirmers(self):
        payment = types.SimpleNamespace(
            id=1,
            booking_id=2,
            status="waiting_payment",
            payment_method=None,
            reference_number=None,
            amount=None,
            currency=None,
            payment_date=None,
            note=None,
            agency_confirmed_at=None,
            customer_confirmed_at=None,
            agency_confirmed_by_user_id=None,
            customer_confirmed_by_user_id=None,
            created_at=_BASE_TIME,
        )
        validated = schemas.TripBookingPaymentRecord.model_validate(payment)
        self.assertIsNone(validated.agency_confirmed_by_user_id)
        self.assertIsNone(validated.customer_confirmed_by_user_id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
