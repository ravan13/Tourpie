"""P2 (Sprint 2) regression tests for ORM cascade alignment.

These tests pin the ORM-side half of the referential-integrity work described in
``docs/REFERENTIAL_INTEGRITY_POLICY.md`` §11. The policy records eleven
relationships whose former ``cascade="all, delete-orphan"`` contradicted the
approved retention rules (marked ``⚠`` in §10 / §11). The ORM cascade must not
silently delete — nor orphan — records the policy says must be retained:

  * §6/§10d — classic ``Booking`` (leaf);
  * §7/§10e — ``TripRequest.offers`` and ``TripOffer.booking`` (RESTRICT),
    ``TripOffer.messages`` (SET NULL, reconciled with ``passive_deletes``);
  * §8/§10f — every ``TripBooking`` child collection (RESTRICT);
  * §9/§10a/§10g — ``User.conversations`` and ``Conversation.messages`` (RESTRICT).

Two complementary proofs are used:

  1. **Introspection** — no retained relationship carries ``delete-orphan``, the
     disposable (approved ``CASCADE``) relationships still do, and
     ``TripOffer.messages`` delegates to the database via ``passive_deletes``.
  2. **Behaviour** — with a real in-memory SQLite database, a parent hard-delete
     either keeps the retained child (``passive_deletes``) or is blocked by the
     non-nullable child FK, and the child row always survives after rollback.

Everything here is read-only with respect to the database: an in-memory SQLite
instance is created and dropped per test. No migration runs, no hosted or
production connection is opened, and no persistent state is written.
"""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, inspect  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import trip_marketplace  # noqa: E402

PASSWORD = "StrongPass1"

# Relationships whose approved DB rule is RESTRICT: retained history must NOT be
# deleted by an ORM cascade from the parent.
RETAINED_RELATIONSHIPS = [
    (models.User, "conversations"),
    (models.Conversation, "messages"),
    (models.TripRequest, "offers"),
    (models.TripOffer, "booking"),
    (models.TripBooking, "timeline_events"),
    (models.TripBooking, "documents"),
    (models.TripBooking, "payments"),
    (models.TripBooking, "checklist_items"),
    (models.TripBooking, "review"),
    (models.TripBooking, "messages"),
]

# Disposable operational / UGC scaffolding whose approved rule IS CASCADE: these
# keep ``delete-orphan`` on purpose.
DISPOSABLE_RELATIONSHIPS = [
    (models.User, "favorites"),
    (models.User, "notifications"),
    (models.User, "sessions"),
    (models.Agency, "availability_entries"),
    (models.Agency, "team_members"),
    (models.CommunityPost, "comments"),
    (models.CommunityPost, "likes"),
    (models.CommunityPost, "bookmarks"),
    (models.TripRequest, "matches"),
]


def _relationship(model, attr):
    return inspect(model).relationships[attr]


class CascadeIntrospectionTests(unittest.TestCase):
    def test_retained_relationships_have_no_delete_orphan(self):
        for model, attr in RETAINED_RELATIONSHIPS:
            with self.subTest(model=model.__name__, attr=attr):
                rel = _relationship(model, attr)
                self.assertNotIn(
                    "delete-orphan",
                    rel.cascade,
                    f"{model.__name__}.{attr} must not delete-orphan retained records",
                )

    def test_disposable_relationships_keep_delete_orphan(self):
        for model, attr in DISPOSABLE_RELATIONSHIPS:
            with self.subTest(model=model.__name__, attr=attr):
                rel = _relationship(model, attr)
                self.assertIn(
                    "delete-orphan",
                    rel.cascade,
                    f"{model.__name__}.{attr} is approved CASCADE and should keep delete-orphan",
                )

    def test_trip_offer_messages_uses_passive_deletes(self):
        rel = _relationship(models.TripOffer, "messages")
        self.assertTrue(rel.passive_deletes, "TripOffer.messages must rely on the DB (passive_deletes)")
        self.assertNotIn("delete-orphan", rel.cascade)

    def test_trip_offer_message_fk_is_nullable(self):
        # The SET NULL rule requires a nullable FK so a message can outlive its offer.
        col = models.TripOfferMessage.__table__.c.trip_offer_id
        self.assertTrue(col.nullable, "trip_offer_messages.trip_offer_id must stay nullable")


class OrmAlignmentBase(unittest.TestCase):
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

    def _next(self):
        self._seq += 1
        return self._seq

    def seed_user(self, role, agency_id=None):
        seq = self._next()
        user = models.User(
            email=f"user{seq}@example.com",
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

    def seed_agency(self, name="Agency"):
        seq = self._next()
        agency = models.Agency(
            name=f"{name} {seq}",
            contact_email=f"agency{seq}@example.com",
            status=models.AgencyStatus.ACTIVE.value,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def seed_conversation(self, user_id, agency_id):
        conv = models.Conversation(user_id=user_id, agency_id=agency_id)
        self.db.add(conv)
        self.db.commit()
        self.db.refresh(conv)
        return conv

    def seed_message(self, conversation_id, sender_user_id, content="hello"):
        msg = models.Message(
            conversation_id=conversation_id,
            sender_role=models.MessageSenderRole.USER,
            sender_user_id=sender_user_id,
            content=content,
        )
        self.db.add(msg)
        self.db.commit()
        self.db.refresh(msg)
        return msg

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

    def seed_offer_message(self, request_id, offer_id, user_id, agency_id):
        msg = models.TripOfferMessage(
            trip_request_id=request_id,
            trip_offer_id=offer_id,
            user_id=user_id,
            agency_id=agency_id,
            sender_role=models.MessageSenderRole.AGENCY,
            sender_user_id=user_id,
            content="offer note",
        )
        self.db.add(msg)
        self.db.commit()
        self.db.refresh(msg)
        return msg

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

    def seed_match(self, request_id, agency_id):
        match = models.TripRequestAgencyMatch(
            trip_request_id=request_id, agency_id=agency_id, status="pending"
        )
        self.db.add(match)
        self.db.commit()
        self.db.refresh(match)
        return match

    # -- TripBooking children ---------------------------------------------
    def seed_timeline(self, booking_id):
        row = models.TripBookingTimelineEvent(booking_id=booking_id, event_type="created")
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def seed_document(self, booking_id, uploader_user_id):
        row = models.TripBookingDocument(
            booking_id=booking_id,
            uploader_user_id=uploader_user_id,
            file_url="https://example.com/f.pdf",
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def seed_payment(self, booking_id):
        row = models.TripBookingPaymentRecord(booking_id=booking_id)
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def seed_checklist(self, booking_id):
        row = models.TripBookingChecklistItem(booking_id=booking_id, label="passport")
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def seed_booking_message(self, booking_id, sender_user_id):
        row = models.TripBookingMessage(
            booking_id=booking_id,
            sender_role=models.MessageSenderRole.USER,
            sender_user_id=sender_user_id,
            content="hi",
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def seed_review(self, booking_id, request_id, user_id, agency_id):
        row = models.TripBookingReview(
            booking_id=booking_id,
            trip_request_id=request_id,
            user_id=user_id,
            agency_id=agency_id,
            rating=5,
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row


class RetainedRecordSurvivalTests(OrmAlignmentBase):
    """A parent hard-delete must never destroy — or silently orphan — history."""

    def test_deleting_offer_keeps_its_messages(self):
        # TripOffer.messages is SET NULL: the message outlives the offer.
        customer = self.seed_user(models.UserRole.USER)
        agency = self.seed_agency()
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        req = self.seed_trip_request(customer.id)
        offer = self.seed_offer(req.id, agency.id, owner.id)
        message = self.seed_offer_message(req.id, offer.id, owner.id, agency.id)

        self.db.delete(offer)
        self.db.commit()  # passive_deletes => the ORM issues no child DELETE

        self.assertIsNone(self.db.query(models.TripOffer).filter(models.TripOffer.id == offer.id).first())
        survivor = self.db.query(models.TripOfferMessage).filter(
            models.TripOfferMessage.id == message.id
        ).first()
        self.assertIsNotNone(survivor, "offer message must survive the offer delete")
        self.assertEqual(survivor.trip_request_id, req.id)

    def test_deleting_offer_with_booking_is_blocked_and_booking_survives(self):
        customer = self.seed_user(models.UserRole.USER)
        agency = self.seed_agency()
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        req = self.seed_trip_request(customer.id)
        offer = self.seed_offer(req.id, agency.id, owner.id)
        booking = self.seed_trip_booking(req.id, offer.id, customer.id, agency.id)

        with self.assertRaises(IntegrityError):
            self.db.delete(offer)
            self.db.commit()

        self.db.rollback()
        self.assertIsNotNone(
            self.db.query(models.TripBooking).filter(models.TripBooking.id == booking.id).first(),
            "trip booking must never cascade away with its offer",
        )

    def test_deleting_trip_request_with_offer_is_blocked_and_offer_survives(self):
        customer = self.seed_user(models.UserRole.USER)
        agency = self.seed_agency()
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        req = self.seed_trip_request(customer.id)
        offer = self.seed_offer(req.id, agency.id, owner.id)
        self.seed_match(req.id, agency.id)

        with self.assertRaises(IntegrityError):
            self.db.delete(req)
            self.db.commit()

        self.db.rollback()
        self.assertIsNotNone(
            self.db.query(models.TripOffer).filter(models.TripOffer.id == offer.id).first(),
            "offers must not vanish silently with the request",
        )

    def test_deleting_conversation_with_messages_is_blocked_and_messages_survive(self):
        customer = self.seed_user(models.UserRole.USER)
        agency = self.seed_agency()
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        conv = self.seed_conversation(customer.id, agency.id)
        message = self.seed_message(conv.id, owner.id)

        with self.assertRaises(IntegrityError):
            self.db.delete(conv)
            self.db.commit()

        self.db.rollback()
        self.assertIsNotNone(
            self.db.query(models.Message).filter(models.Message.id == message.id).first(),
            "dispute messages must be retained",
        )

    def test_deleting_user_with_conversation_is_blocked_and_conversation_survives(self):
        customer = self.seed_user(models.UserRole.USER)
        agency = self.seed_agency()
        conv = self.seed_conversation(customer.id, agency.id)

        with self.assertRaises(IntegrityError):
            self.db.delete(customer)
            self.db.commit()

        self.db.rollback()
        self.assertIsNotNone(
            self.db.query(models.Conversation).filter(models.Conversation.id == conv.id).first(),
            "conversations must not cascade away with the user",
        )

    def test_deleting_trip_booking_with_children_is_blocked_and_children_survive(self):
        customer = self.seed_user(models.UserRole.USER)
        agency = self.seed_agency()
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        req = self.seed_trip_request(customer.id)
        offer = self.seed_offer(req.id, agency.id, owner.id)
        booking = self.seed_trip_booking(req.id, offer.id, customer.id, agency.id)
        children = {
            "timeline": self.seed_timeline(booking.id),
            "document": self.seed_document(booking.id, owner.id),
            "payment": self.seed_payment(booking.id),
            "checklist": self.seed_checklist(booking.id),
            "message": self.seed_booking_message(booking.id, customer.id),
            "review": self.seed_review(booking.id, req.id, customer.id, agency.id),
        }

        with self.assertRaises(IntegrityError):
            self.db.delete(booking)
            self.db.commit()

        self.db.rollback()
        self.assertIsNotNone(
            self.db.query(models.TripBookingTimelineEvent)
            .filter(models.TripBookingTimelineEvent.id == children["timeline"].id)
            .first()
        )
        self.assertIsNotNone(
            self.db.query(models.TripBookingDocument)
            .filter(models.TripBookingDocument.id == children["document"].id)
            .first()
        )
        self.assertIsNotNone(
            self.db.query(models.TripBookingPaymentRecord)
            .filter(models.TripBookingPaymentRecord.id == children["payment"].id)
            .first()
        )
        self.assertIsNotNone(
            self.db.query(models.TripBookingChecklistItem)
            .filter(models.TripBookingChecklistItem.id == children["checklist"].id)
            .first()
        )
        self.assertIsNotNone(
            self.db.query(models.TripBookingMessage)
            .filter(models.TripBookingMessage.id == children["message"].id)
            .first()
        )
        self.assertIsNotNone(
            self.db.query(models.TripBookingReview)
            .filter(models.TripBookingReview.id == children["review"].id)
            .first()
        )


class ArchivePreservesRetainedChildrenTests(OrmAlignmentBase):
    def test_archiving_trip_request_preserves_offer_messages(self):
        customer = self.seed_user(models.UserRole.USER)
        agency = self.seed_agency()
        owner = self.seed_user(models.UserRole.AGENCY, agency_id=agency.id)
        req = self.seed_trip_request(customer.id)
        offer = self.seed_offer(req.id, agency.id, owner.id)
        offer_message = self.seed_offer_message(req.id, offer.id, owner.id, agency.id)
        match = self.seed_match(req.id, agency.id)

        result = trip_marketplace.delete_trip_request(
            req.id, db=self.db, user=customer, _={}
        )

        self.assertEqual(result, {"deleted": True, "archived": True})
        # Request archived, not deleted.
        stored = self.db.query(models.TripRequest).filter(models.TripRequest.id == req.id).first()
        self.assertIsNotNone(stored)
        self.assertEqual(getattr(stored.status, "value", stored.status), "archived")
        # Offer + its messages retained.
        self.assertIsNotNone(
            self.db.query(models.TripOffer).filter(models.TripOffer.id == offer.id).first()
        )
        self.assertIsNotNone(
            self.db.query(models.TripOfferMessage)
            .filter(models.TripOfferMessage.id == offer_message.id)
            .first()
        )
        # Only the disposable matching scaffolding is removed.
        self.assertIsNone(
            self.db.query(models.TripRequestAgencyMatch)
            .filter(models.TripRequestAgencyMatch.id == match.id)
            .first()
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
