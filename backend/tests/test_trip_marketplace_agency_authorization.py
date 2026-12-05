"""Step 6D authorization tests for the trip marketplace router agency operations.

Before Step 6D the router's agency helpers (``_require_agency_access`` and
``_require_booking_access``) trusted only ``user.role`` and ``user.agency_id``:
they never looked the agency up, never checked the canonical ``active`` status
and therefore let ``pending`` / ``rejected`` / ``suspended`` / ``deleted``
agencies keep operating. Step 6D routes every agency-side operation through the
shared ``require_approved_agency`` dependency (via the local
``_require_agency_access`` / ``_require_booking_access`` helpers):

  * the caller must hold the ``agency`` role and own an existing agency whose
    canonical status is ``active``;
  * ownership is verified through the authoritative database relationships
    (``trip_request_agency_matches.agency_id``, ``trip_offers.agency_id``,
    ``trip_bookings.agency_id`` and, for reviews, the owning booking);
  * any client-supplied agency id is ignored — the router accepts no such input.

Admins keep their dedicated ``/admin/*`` routes and their existing denial on the
agency-only operations; customers keep access to their own requests, offers,
bookings, messages and reviews only. ``_agency_is_matchable`` (Step 4) and the
``custom_trip_requests_enabled`` feature flag are unchanged.

A real in-memory SQLite database is used (no hosted/production connection) and
the router handlers are invoked directly in-process.

Run with:
    backend/.venv/Scripts/python.exe tests/test_trip_marketplace_agency_authorization.py
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, deps, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import trip_marketplace as tm  # noqa: E402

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


class TripMarketplaceAuthorizationBase(unittest.TestCase):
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

    def seed_agency(self, name="Agency", status=models.AgencyStatus.ACTIVE.value, flag=True):
        seq = self._next()
        agency = models.Agency(
            name=f"{name} {seq}",
            contact_email=f"agency{seq}@example.com",
            status=status,
            custom_trip_requests_enabled=flag,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def seed_customer(self, role=models.UserRole.USER):
        return self.seed_user(f"customer{self._next()}@example.com", role)

    def seed_agency_user(self, agency_id, email=None):
        return self.seed_user(email or f"agency-user{self._next()}@example.com", models.UserRole.AGENCY, agency_id=agency_id)

    def seed_request(self, user_id, status=models.TripRequestStatus.SUBMITTED, ideal_budget=1000.0):
        seq = self._next()
        req = models.TripRequest(
            request_code=f"TPR-{seq:05d}",
            user_id=user_id,
            destination="Baku",
            country="Azerbaijan",
            status=status,
            ideal_budget=ideal_budget,
            budget_currency="USD",
        )
        self.db.add(req)
        self.db.commit()
        self.db.refresh(req)
        return req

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

    def seed_offer(self, request_id, agency_id, created_by_user_id, status=models.TripOfferStatus.SUBMITTED, price=500.0):
        offer = models.TripOffer(
            trip_request_id=request_id,
            agency_id=agency_id,
            created_by_user_id=created_by_user_id,
            currency="USD",
            price=price,
            total_price=price,
            status=status,
        )
        self.db.add(offer)
        self.db.commit()
        self.db.refresh(offer)
        return offer

    def seed_booking(self, request_id, offer_id, user_id, agency_id):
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

    def seed_review(self, booking, rating=5):
        review = models.TripBookingReview(
            booking_id=booking.id,
            trip_request_id=booking.trip_request_id,
            user_id=booking.user_id,
            agency_id=booking.agency_id,
            rating=rating,
        )
        self.db.add(review)
        self.db.commit()
        self.db.refresh(review)
        return review

    def seed_offer_message(self, request_id, offer_id, user_id, agency_id, content="hello"):
        msg = models.TripOfferMessage(
            trip_request_id=request_id,
            trip_offer_id=offer_id,
            user_id=user_id,
            agency_id=agency_id,
            sender_role=models.MessageSenderRole.USER,
            sender_user_id=user_id,
            content=content,
        )
        self.db.add(msg)
        self.db.commit()
        self.db.refresh(msg)
        return msg

    def build_world(self, *, agency_status=models.AgencyStatus.ACTIVE.value, flag=True):
        """A customer, an agency (with owner), a matched request, offer, booking and review."""
        customer = self.seed_customer()
        agency = self.seed_agency("World", agency_status, flag)
        owner = self.seed_agency_user(agency.id)
        req = self.seed_request(customer.id)
        match = self.seed_match(req.id, agency.id)
        offer = self.seed_offer(req.id, agency.id, owner.id)
        booking = self.seed_booking(req.id, offer.id, customer.id, agency.id)
        review = self.seed_review(booking)
        return types.SimpleNamespace(
            customer=customer, agency=agency, owner=owner, request=req,
            match=match, offer=offer, booking=booking, review=review,
        )

    # -- operation sets ---------------------------------------------------
    def offer_body(self, price=400.0):
        return schemas.TripOfferCreateRequest(price=price, currency="USD")

    def agency_scoped_ops(self, user):
        """Agency operations that return a caller-scoped list."""
        return [
            ("incoming", lambda: tm.list_agency_incoming_requests(db=self.db, user=user, _={})),
            ("bookings", lambda: tm.list_my_trip_bookings(status=None, db=self.db, user=user)),
        ]

    def agency_target_ops(self, user, world):
        """Agency operations that act on one specific request/offer/booking/review."""
        return [
            ("match", lambda: tm.get_agency_trip_request_match(world.request.id, db=self.db, user=user, _={})),
            ("viewed", lambda: tm.mark_agency_trip_request_viewed(world.request.id, db=self.db, user=user, _={})),
            ("interested", lambda: tm.mark_agency_trip_request_interested(world.request.id, db=self.db, user=user, _={})),
            ("decline", lambda: tm.decline_trip_request(world.request.id, reason=None, db=self.db, user=user, _={})),
            ("list-offers", lambda: tm.list_agency_trip_request_offers(world.request.id, db=self.db, user=user, _={})),
            ("create-offer", lambda: tm.create_trip_offer(world.request.id, self.offer_body(), db=self.db, user=user, _={})),
            ("update-offer", lambda: tm.update_trip_offer(world.offer.id, schemas.TripOfferUpdateRequest(price=600.0), db=self.db, user=user, _={})),
            ("submit-offer", lambda: tm.submit_trip_offer(world.offer.id, db=self.db, user=user, _={})),
            ("cancel-offer", lambda: tm.cancel_trip_offer(world.offer.id, db=self.db, user=user, _={})),
            ("get-offer", lambda: tm.get_trip_offer(world.offer.id, db=self.db, user=user)),
            ("offer-messages", lambda: tm.list_trip_offer_messages(world.offer.id, db=self.db, user=user)),
            ("send-offer-message", lambda: tm.send_trip_offer_message(world.offer.id, schemas.TripOfferMessageCreateRequest(content="hi"), db=self.db, user=user)),
            ("workspace", lambda: tm.get_trip_booking_workspace(world.booking.id, db=self.db, user=user)),
            ("get-booking", lambda: tm.get_trip_booking(world.booking.id, db=self.db, user=user)),
            ("review-response", lambda: tm.agency_respond_trip_booking_review(world.booking.id, schemas.TripBookingAgencyReviewResponseRequest(agency_response="thanks"), db=self.db, user=user, _={})),
        ]

    def agency_ops(self, user, world):
        return self.agency_scoped_ops(user) + self.agency_target_ops(user, world)

    def agency_only_ops(self, user, world):
        """Operations reserved for agency callers.

        Only the routes that unconditionally run the agency guard are included:
        the caller-scoped ``incoming`` listing plus the agency-only target
        operations. Mixed-access routes (``get_trip_offer``,
        ``list_trip_offer_messages``, ``send_trip_offer_message``,
        ``get_trip_booking_workspace``, ``get_trip_booking`` and
        ``list_my_trip_bookings``) are intentionally excluded because a customer
        legitimately reaches its own resources there.
        """
        return [
            ("incoming", lambda: tm.list_agency_incoming_requests(db=self.db, user=user, _={})),
            ("match", lambda: tm.get_agency_trip_request_match(world.request.id, db=self.db, user=user, _={})),
            ("viewed", lambda: tm.mark_agency_trip_request_viewed(world.request.id, db=self.db, user=user, _={})),
            ("interested", lambda: tm.mark_agency_trip_request_interested(world.request.id, db=self.db, user=user, _={})),
            ("decline", lambda: tm.decline_trip_request(world.request.id, reason=None, db=self.db, user=user, _={})),
            ("list-offers", lambda: tm.list_agency_trip_request_offers(world.request.id, db=self.db, user=user, _={})),
            ("create-offer", lambda: tm.create_trip_offer(world.request.id, self.offer_body(), db=self.db, user=user, _={})),
            ("update-offer", lambda: tm.update_trip_offer(world.offer.id, schemas.TripOfferUpdateRequest(price=600.0), db=self.db, user=user, _={})),
            ("submit-offer", lambda: tm.submit_trip_offer(world.offer.id, db=self.db, user=user, _={})),
            ("cancel-offer", lambda: tm.cancel_trip_offer(world.offer.id, db=self.db, user=user, _={})),
            ("review-response", lambda: tm.agency_respond_trip_booking_review(world.booking.id, schemas.TripBookingAgencyReviewResponseRequest(agency_response="thanks"), db=self.db, user=user, _={})),
        ]

    def assert_denied(self, checks, detail):
        for label, fn in checks:
            with self.assertRaises(HTTPException, msg=label) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, 403, label)
            self.assertEqual(ctx.exception.detail, detail, label)


class ActiveAgencyMarketplaceTests(TripMarketplaceAuthorizationBase):
    def test_active_agency_lists_only_its_matched_requests(self):
        mine = self.build_world()
        theirs = self.build_world()

        listed = tm.list_agency_incoming_requests(db=self.db, user=mine.owner, _={})

        self.assertEqual([r.id for r in listed], [mine.request.id])
        self.assertNotIn(theirs.request.id, [r.id for r in listed])

    def test_active_agency_drives_its_match_status(self):
        world = self.build_world()

        viewed = tm.mark_agency_trip_request_viewed(world.request.id, db=self.db, user=world.owner, _={})
        self.assertEqual(viewed.status, models.MatchAgencyStatus.VIEWED.value)

        interested = tm.mark_agency_trip_request_interested(world.request.id, db=self.db, user=world.owner, _={})
        self.assertEqual(interested.status, models.MatchAgencyStatus.INTERESTED.value)

        declined = tm.decline_trip_request(world.request.id, reason="full", db=self.db, user=world.owner, _={})
        self.assertEqual(declined.status, models.MatchAgencyStatus.REJECTED.value)
        self.assertEqual(declined.declined_reason, "full")

        fetched = tm.get_agency_trip_request_match(world.request.id, db=self.db, user=world.owner, _={})
        self.assertEqual(fetched.id, world.match.id)

    def test_active_agency_creates_updates_submits_and_cancels_own_offer(self):
        customer = self.seed_customer()
        agency = self.seed_agency("Lifecycle")
        owner = self.seed_agency_user(agency.id)
        req = self.seed_request(customer.id)
        self.seed_match(req.id, agency.id)

        draft = tm.create_trip_offer(
            req.id,
            schemas.TripOfferCreateRequest(price=400.0, currency="USD", is_draft=True),
            db=self.db, user=owner, _={},
        )
        self.assertEqual(draft.status, models.TripOfferStatus.DRAFT)
        self.assertEqual(draft.agency_id, agency.id)

        submitted = tm.update_trip_offer(
            draft.id, schemas.TripOfferUpdateRequest(price=450.0, submit=True),
            db=self.db, user=owner, _={},
        )
        self.assertEqual(submitted.status, models.TripOfferStatus.SUBMITTED)
        self.assertEqual(submitted.total_price, 450.0)

        cancelled = tm.cancel_trip_offer(draft.id, db=self.db, user=owner, _={})
        self.assertEqual(cancelled.status, models.TripOfferStatus.CANCELLED)

    def test_active_agency_lists_own_offers_and_reads_own_workspace(self):
        world = self.build_world()

        offers = tm.list_agency_trip_request_offers(world.request.id, db=self.db, user=world.owner, _={})
        self.assertEqual([o.id for o in offers], [world.offer.id])

        listed_bookings = tm.list_my_trip_bookings(status=None, db=self.db, user=world.owner)
        self.assertEqual([b.id for b in listed_bookings], [world.booking.id])

        workspace = tm.get_trip_booking_workspace(world.booking.id, db=self.db, user=world.owner)
        self.assertEqual(workspace.booking.id, world.booking.id)

    def test_active_agency_reads_and_sends_offer_messages(self):
        world = self.build_world()
        self.seed_offer_message(world.request.id, world.offer.id, world.customer.id, world.agency.id)

        rows = tm.list_trip_offer_messages(world.offer.id, db=self.db, user=world.owner)
        self.assertEqual(len(rows), 1)

        sent = tm.send_trip_offer_message(
            world.offer.id, schemas.TripOfferMessageCreateRequest(content="hello back"),
            db=self.db, user=world.owner,
        )
        self.assertEqual(sent.content, "hello back")
        self.assertEqual(sent.sender_role, models.MessageSenderRole.AGENCY)
        self.assertEqual(sent.agency_id, world.agency.id)

    def test_active_agency_responds_to_own_booking_review(self):
        world = self.build_world()

        rv = tm.agency_respond_trip_booking_review(
            world.booking.id, schemas.TripBookingAgencyReviewResponseRequest(agency_response="Thank you!"),
            db=self.db, user=world.owner, _={},
        )
        self.assertEqual(rv.agency_response, "Thank you!")
        self.assertIsNotNone(rv.agency_response_at)


class NonActiveAgencyDeniedTests(TripMarketplaceAuthorizationBase):
    def test_non_active_agencies_are_denied_every_agency_operation(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                world = self.build_world(agency_status=status_value)
                self.assert_denied(self.agency_ops(world.owner, world), "Agency is not active")


class AgencyOwnershipIsolationTests(TripMarketplaceAuthorizationBase):
    def test_agency_cannot_reach_another_agencys_match(self):
        mine = self.build_world()
        theirs = self.build_world()

        with self.assertRaises(HTTPException) as ctx:
            tm.get_agency_trip_request_match(theirs.request.id, db=self.db, user=mine.owner, _={})
        self.assertEqual(ctx.exception.status_code, 404)

    def test_agency_cannot_touch_another_agencys_offer(self):
        mine = self.build_world()
        theirs = self.build_world()

        self.assert_denied(
            [
                ("list-offers", lambda: tm.list_agency_trip_request_offers(theirs.request.id, db=self.db, user=mine.owner, _={})),
                ("create-offer", lambda: tm.create_trip_offer(theirs.request.id, self.offer_body(), db=self.db, user=mine.owner, _={})),
                ("update-offer", lambda: tm.update_trip_offer(theirs.offer.id, schemas.TripOfferUpdateRequest(price=1.0), db=self.db, user=mine.owner, _={})),
                ("submit-offer", lambda: tm.submit_trip_offer(theirs.offer.id, db=self.db, user=mine.owner, _={})),
                ("cancel-offer", lambda: tm.cancel_trip_offer(theirs.offer.id, db=self.db, user=mine.owner, _={})),
                ("get-offer", lambda: tm.get_trip_offer(theirs.offer.id, db=self.db, user=mine.owner)),
            ],
            "Not allowed",
        )

    def test_agency_cannot_read_or_send_messages_on_another_agencys_offer(self):
        mine = self.build_world()
        theirs = self.build_world()

        self.assert_denied(
            [
                ("offer-messages", lambda: tm.list_trip_offer_messages(theirs.offer.id, db=self.db, user=mine.owner)),
                ("send-offer-message", lambda: tm.send_trip_offer_message(
                    theirs.offer.id, schemas.TripOfferMessageCreateRequest(content="x"), db=self.db, user=mine.owner)),
            ],
            "Not allowed",
        )

    def test_agency_cannot_open_another_agencys_booking_or_review(self):
        mine = self.build_world()
        theirs = self.build_world()

        self.assert_denied(
            [
                ("workspace", lambda: tm.get_trip_booking_workspace(theirs.booking.id, db=self.db, user=mine.owner)),
                ("get-booking", lambda: tm.get_trip_booking(theirs.booking.id, db=self.db, user=mine.owner)),
                ("review-response", lambda: tm.agency_respond_trip_booking_review(
                    theirs.booking.id, schemas.TripBookingAgencyReviewResponseRequest(agency_response="x"),
                    db=self.db, user=mine.owner, _={})),
            ],
            "Not allowed",
        )

    def test_agency_user_without_link_is_denied(self):
        world = self.build_world()
        orphan = self.seed_user("orphan@example.com", models.UserRole.AGENCY)

        self.assert_denied(self.agency_ops(orphan, world), "Agency access required")

    def test_customer_is_denied_agency_operations(self):
        world = self.build_world()

        self.assert_denied(self.agency_only_ops(world.customer, world), "Agency access required")

    def test_router_accepts_no_client_supplied_agency_id(self):
        # No route in this router declares an ``agency_id`` path, query, or body
        # parameter, so a caller cannot supply an agency id at all: every agency
        # id used for authorization is derived server-side from the caller.
        for route in tm.router.routes:
            dependant = route.dependant
            names = set()
            names.update(p.name for p in dependant.path_params)
            names.update(p.name for p in dependant.query_params)
            for body_param in dependant.body_params:
                model_fields = getattr(getattr(body_param, "field_info", None), "annotation", None)
                fields = getattr(model_fields, "model_fields", None)
                if fields:
                    names.update(fields.keys())
            self.assertNotIn("agency_id", names, route.path)


class CustomerIsolationTests(TripMarketplaceAuthorizationBase):
    def test_customer_can_access_own_resources(self):
        world = self.build_world()

        offers = tm.list_trip_request_offers(world.request.id, db=self.db, user=world.customer, _={})
        self.assertEqual([o.id for o in offers], [world.offer.id])

        workspace = tm.get_trip_booking_workspace(world.booking.id, db=self.db, user=world.customer)
        self.assertEqual(workspace.booking.id, world.booking.id)

        review = tm.get_trip_booking_review(world.booking.id, db=self.db, user=world.customer)
        self.assertEqual(review.id, world.review.id)

    def test_customer_cannot_access_another_customers_resources(self):
        victim = self.build_world()
        intruder = self.seed_customer()

        with self.assertRaises(HTTPException) as ctx:
            tm.get_trip_request(victim.request.id, db=self.db, user=intruder)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Not allowed")

        self.assert_denied(
            [
                ("request-offers", lambda: tm.list_trip_request_offers(victim.request.id, db=self.db, user=intruder, _={})),
                ("workspace", lambda: tm.get_trip_booking_workspace(victim.booking.id, db=self.db, user=intruder)),
                ("get-booking", lambda: tm.get_trip_booking(victim.booking.id, db=self.db, user=intruder)),
                ("offers-me", lambda: [o.id for o in tm.list_trip_offer_messages(victim.offer.id, db=self.db, user=intruder)]),
            ],
            "Not allowed",
        )


class AdminCompatibilityTests(TripMarketplaceAuthorizationBase):
    def test_admin_can_use_dedicated_listing_routes(self):
        world = self.build_world()
        admin = self.seed_customer(models.UserRole.ADMIN)

        self.assertEqual([r.id for r in tm.admin_list_trip_requests(db=self.db, _=admin, __={})], [world.request.id])
        self.assertEqual([o.id for o in tm.admin_list_trip_offers(db=self.db, _=admin, __={})], [world.offer.id])
        self.assertEqual([b.id for b in tm.admin_list_trip_bookings(db=self.db, _=admin, __={})], [world.booking.id])

    def test_admin_can_open_any_booking_workspace(self):
        world = self.build_world()
        admin = self.seed_customer(models.UserRole.ADMIN)

        workspace = tm.get_trip_booking_workspace(world.booking.id, db=self.db, user=admin)
        self.assertEqual(workspace.booking.id, world.booking.id)

    def test_admin_still_denied_on_agency_only_routes(self):
        world = self.build_world()
        admin = self.seed_customer(models.UserRole.ADMIN)

        self.assert_denied(
            [
                ("incoming", lambda: tm.list_agency_incoming_requests(db=self.db, user=admin, _={})),
                ("create-offer", lambda: tm.create_trip_offer(world.request.id, self.offer_body(), db=self.db, user=admin, _={})),
            ],
            "Agency access required",
        )


class MatchingFeatureFlagTests(TripMarketplaceAuthorizationBase):
    def test_agency_is_matchable_requires_active_and_enabled(self):
        active_enabled = types.SimpleNamespace(status="active", custom_trip_requests_enabled=True)
        self.assertTrue(tm._agency_is_matchable(active_enabled))

        self.assertFalse(tm._agency_is_matchable(types.SimpleNamespace(status="active", custom_trip_requests_enabled=False)))
        self.assertFalse(tm._agency_is_matchable(types.SimpleNamespace(status="active", custom_trip_requests_enabled=None)))
        # The flag must be exactly True — a truthy non-bool is not accepted.
        self.assertFalse(tm._agency_is_matchable(types.SimpleNamespace(status="active", custom_trip_requests_enabled=1)))
        # Status is normalized (trimmed + lowercased) before comparison, so
        # casing/whitespace variants of ``active`` still match.
        for status_value in ("ACTIVE", "Active", "ACTIVE ", " active "):
            with self.subTest(status=status_value):
                self.assertTrue(tm._agency_is_matchable(types.SimpleNamespace(status=status_value, custom_trip_requests_enabled=True)))
        for status_value in NON_ACTIVE_STATUSES + ("approved", ""):
            with self.subTest(status=status_value):
                self.assertFalse(tm._agency_is_matchable(types.SimpleNamespace(status=status_value, custom_trip_requests_enabled=True)))
        self.assertFalse(tm._agency_is_matchable(None))

    def test_active_but_disabled_agency_cannot_submit_offers(self):
        customer = self.seed_customer()
        agency = self.seed_agency("Disabled", flag=False)
        owner = self.seed_agency_user(agency.id)
        req = self.seed_request(customer.id)
        self.seed_match(req.id, agency.id)

        with self.assertRaises(HTTPException) as ctx:
            tm.create_trip_offer(req.id, self.offer_body(), db=self.db, user=owner, _={})
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Agency cannot submit offers")


class MockedTripRequestSubmissionEndpointTests(TripMarketplaceAuthorizationBase):
    def test_all_routes_require_authentication(self):
        for route in tm.router.routes:
            with self.subTest(path=f"{route.path} {sorted(route.methods)}"):
                self.assertIn(deps.get_current_user, dependency_calls(route.dependant))


if __name__ == "__main__":
    unittest.main(verbosity=2)
