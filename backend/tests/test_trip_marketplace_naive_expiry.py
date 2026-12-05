"""Regression tests for naive/aware expiry comparisons in ``trip_marketplace``.

``accept_trip_offer`` (``POST /trip-offers/{id}/accept``) and
``create_trip_offer`` (``POST /agency/trip-requests/{id}/offers``) compare
``offer.expires_at`` / ``req.expires_at`` against ``_utcnow()`` (aware UTC).
Because the SQLAlchemy columns use ``DateTime`` without ``timezone=True``, a
value reloaded from the database is naive, and comparing it against an aware
datetime raised::

    TypeError: can't compare offset-naive and offset-aware datetimes

These tests persist an aware UTC expiry, force a genuine reload from the
database (a fresh session, so the identity map cannot mask the naive value),
confirm the reloaded value is naive under the SQLite test setup, and then
exercise both expiry paths for the expired and non-expired cases.

Isolated in-memory SQLite only; never a production or external database.

Run with:
    backend/.venv/Scripts/python.exe tests/test_trip_marketplace_naive_expiry.py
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

from app import models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import trip_marketplace as tm  # noqa: E402


UTC = datetime.timezone.utc


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False
        )

    def tearDown(self):
        self.engine.dispose()

    # --- seeding helpers (own session, then closed) ----------------------
    def _seed(self, build):
        """Run ``build(db)`` in a dedicated session and return its result."""
        db = self.Session()
        try:
            result = build(db)
            db.commit()
            return result
        finally:
            db.close()

    def _add_user(self, db, *, email, role=models.UserRole.USER, agency_id=None):
        user = models.User(
            email=email,
            hashed_password="x",
            full_name=email,
            role=role,
            agency_id=agency_id,
        )
        db.add(user)
        db.flush()
        return user

    def _add_agency(self, db, *, name="Agency"):
        agency = models.Agency(
            name=name,
            status="active",
            custom_trip_requests_enabled=True,
        )
        db.add(agency)
        db.flush()
        return agency

    def _reload(self, db, model, row_id):
        """Fetch a row from a session so it is loaded from the database."""
        return db.query(model).filter(model.id == row_id).first()


class AcceptOfferExpiryTests(_Fixture):
    """``offer.expires_at`` guard in ``accept_trip_offer``."""

    def _seed_offer(self, *, expires_at, email, request_code, agency_name):
        def build(db):
            user = self._add_user(db, email=email)
            agency = self._add_agency(db, name=agency_name)
            req = models.TripRequest(
                request_code=request_code,
                user_id=user.id,
                destination="Japan",
                status=models.TripRequestStatus.SUBMITTED,
            )
            db.add(req)
            db.flush()
            offer = models.TripOffer(
                trip_request_id=req.id,
                agency_id=agency.id,
                created_by_user_id=user.id,
                currency="USD",
                price=1000.0,
                total_price=1000.0,
                status=models.TripOfferStatus.SUBMITTED,
                expires_at=expires_at,
            )
            db.add(offer)
            db.flush()
            return user.id, offer.id

        return self._seed(build)

    def test_expired_offer_after_reload_raises_400(self):
        past = datetime.datetime.now(UTC) - datetime.timedelta(hours=1)
        user_id, offer_id = self._seed_offer(
            expires_at=past, email="cust-expired@example.com",
            request_code="TR-EXP-1", agency_name="Agency Expired",
        )

        db = self.Session()
        try:
            offer = self._reload(db, models.TripOffer, offer_id)
            user = self._reload(db, models.User, user_id)
            # The database returns the timestamp without tzinfo.
            self.assertIsNotNone(offer.expires_at)
            self.assertIsNone(offer.expires_at.tzinfo)

            with self.assertRaises(HTTPException) as ctx:
                tm.accept_trip_offer(offer_id, db=db, user=user)
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(ctx.exception.detail, "Offer has expired")
        finally:
            db.close()

    def test_non_expired_offer_after_reload_is_accepted(self):
        future = datetime.datetime.now(UTC) + datetime.timedelta(hours=1)
        user_id, offer_id = self._seed_offer(
            expires_at=future, email="cust-live@example.com",
            request_code="TR-LIVE-1", agency_name="Agency Live",
        )

        db = self.Session()
        try:
            offer = self._reload(db, models.TripOffer, offer_id)
            user = self._reload(db, models.User, user_id)
            self.assertIsNotNone(offer.expires_at)
            self.assertIsNone(offer.expires_at.tzinfo)

            booking = tm.accept_trip_offer(offer_id, db=db, user=user)
            self.assertIsInstance(booking, models.TripBooking)
            self.assertEqual(booking.trip_offer_id, offer_id)
        finally:
            db.close()


class CreateOfferExpiryTests(_Fixture):
    """``req.expires_at`` guard in ``create_trip_offer``."""

    def _seed_request(self, *, expires_at, request_code, agency_name):
        def build(db):
            customer = self._add_user(db, email=f"customer-{request_code}@example.com")
            agency = self._add_agency(db, name=agency_name)
            agent = self._add_user(
                db,
                email=f"agent-{request_code}@example.com",
                role=models.UserRole.AGENCY,
                agency_id=agency.id,
            )
            req = models.TripRequest(
                request_code=request_code,
                user_id=customer.id,
                destination="Japan",
                status=models.TripRequestStatus.SUBMITTED,
                expires_at=expires_at,
            )
            db.add(req)
            db.flush()
            db.add(
                models.TripRequestAgencyMatch(
                    trip_request_id=req.id,
                    agency_id=agency.id,
                    status="pending",
                )
            )
            db.flush()
            return req.id, agent.id

        return self._seed(build)

    @staticmethod
    def _body():
        return schemas.TripOfferCreateRequest(
            is_draft=True,
            price=1000.0,
            currency="USD",
            offer_expiration_hours=48,
        )

    def test_expired_request_after_reload_raises_400(self):
        past = datetime.datetime.now(UTC) - datetime.timedelta(hours=1)
        req_id, agent_id = self._seed_request(
            expires_at=past, request_code="TR-REQ-EXP", agency_name="Agency Req Exp",
        )

        db = self.Session()
        try:
            req = self._reload(db, models.TripRequest, req_id)
            agent = self._reload(db, models.User, agent_id)
            self.assertIsNotNone(req.expires_at)
            self.assertIsNone(req.expires_at.tzinfo)

            with self.assertRaises(HTTPException) as ctx:
                tm.create_trip_offer(req_id, self._body(), db=db, user=agent)
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(ctx.exception.detail, "Request expired")
        finally:
            db.close()

    def test_non_expired_request_after_reload_creates_offer(self):
        future = datetime.datetime.now(UTC) + datetime.timedelta(hours=1)
        req_id, agent_id = self._seed_request(
            expires_at=future, request_code="TR-REQ-LIVE", agency_name="Agency Req Live",
        )

        db = self.Session()
        try:
            req = self._reload(db, models.TripRequest, req_id)
            agent = self._reload(db, models.User, agent_id)
            self.assertIsNotNone(req.expires_at)
            self.assertIsNone(req.expires_at.tzinfo)

            offer = tm.create_trip_offer(req_id, self._body(), db=db, user=agent)
            self.assertIsInstance(offer, models.TripOffer)
            self.assertEqual(offer.trip_request_id, req_id)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
