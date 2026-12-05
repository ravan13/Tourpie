"""Step 6A authorization tests for the agencies router operational gate.

The agency-operational endpoints (statistics, analytics, availability, customers,
reviews and team management) are now gated by the shared ``require_approved_agency``
helper, resolved through ``agencies._resolve_operational_agency``:

  * an ``active`` owning agency may operate on its own agency;
  * ``pending`` / ``rejected`` / ``suspended`` / ``deleted`` agencies are denied;
  * an agency user can never operate on another agency (ownership isolation);
  * admins keep full access to any agency (existing behaviour preserved);
  * onboarding / self-profile endpoints stay usable by a ``pending`` agency;
  * admin-only endpoints reject non-admins;
  * public endpoints stay public and only ever expose ``active`` agencies through
    the anonymous-safe :class:`app.schemas.AgencyPublic` projection, while
    ``GET /agencies/admin/`` + ``GET /agencies/admin/{id}`` are the admin-only
    counterparts returning every canonical status through the full admin schema.

A real in-memory SQLite database is used (no hosted/production connection), and
the router handlers are invoked directly in-process.
"""

import sys
import typing
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, deps, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies  # noqa: E402

PASSWORD = "StrongPass1"

NON_ACTIVE_STATUSES = (
    models.AgencyStatus.PENDING.value,
    models.AgencyStatus.REJECTED.value,
    models.AgencyStatus.SUSPENDED.value,
    models.AgencyStatus.DELETED.value,
)


def find_route(path, method):
    for route in agencies.router.routes:
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set()):
            return route
    raise AssertionError(f"route {method} {path} not found")


def dependency_calls(dependant):
    calls = []
    for dep in dependant.dependencies:
        calls.append(dep.call)
        calls.extend(dependency_calls(dep))
    return calls


class AgencyOperationalBase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.db = Session(bind=engine)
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

    def admin_user(self):
        return self.seed_user("admin@example.com", models.UserRole.ADMIN)

    def customer_user(self):
        return self.seed_user("customer@example.com", models.UserRole.USER)

    def agency_user(self, agency_id):
        return self.seed_user(f"agency-{agency_id}@example.com", models.UserRole.AGENCY, agency_id=agency_id)

    def seed_operational_data(self, agency_id):
        customer = self.seed_user(f"buyer-{agency_id}@example.com", models.UserRole.USER)
        package = models.Package(title="Alpine", description="d", price=1000.0, agency_id=agency_id)
        self.db.add(package)
        self.db.commit()
        self.db.refresh(package)
        self.db.add(models.Booking(user_id=customer.id, package_id=package.id, total_price=250.0, status="confirmed"))
        self.db.add(models.Review(user_id=customer.id, package_id=package.id, rating=5, comment="great"))
        self.db.commit()
        return package

    # -- protected endpoint inventory ------------------------------------
    def operational_calls(self, agency_id, user):
        """Return ``(label, callable)`` for every protected operational endpoint.

        ``team_remove`` first creates a member so the call exercises the real
        delete path rather than a 404.
        """
        availability_body = schemas.AgencyAvailabilityUpsertRequest(
            date="2026-05-01", is_blocked=False, capacity_override=2
        )
        member_body = schemas.AgencyTeamMemberCreateRequest(
            email=f"member-{agency_id}@example.com", full_name="Member", role="staff"
        )
        temp_body = schemas.AgencyTeamMemberCreateRequest(
            email=f"temp-{agency_id}@example.com", full_name="Temp", role="staff"
        )

        def remove_team():
            member = agencies.add_team_member(agency_id, temp_body, db=self.db, user=user)
            return agencies.remove_team_member(agency_id, member.id, db=self.db, user=user)

        return [
            ("stats", lambda: agencies.get_agency_stats(agency_id, db=self.db, user=user)),
            ("availability_list", lambda: agencies.list_availability(
                agency_id, start="2026-05-01", end="2026-05-02", db=self.db, user=user)),
            ("availability_upsert", lambda: agencies.upsert_availability(
                agency_id, availability_body, db=self.db, user=user)),
            ("availability_delete", lambda: agencies.delete_availability(
                agency_id, "2026-05-01", db=self.db, user=user)),
            ("customers", lambda: agencies.list_customers(agency_id, db=self.db, user=user)),
            ("analytics", lambda: agencies.get_analytics(agency_id, db=self.db, user=user)),
            ("reviews", lambda: agencies.list_agency_reviews(agency_id, db=self.db, user=user)),
            ("team_list", lambda: agencies.list_team(agency_id, db=self.db, user=user)),
            ("team_add", lambda: agencies.add_team_member(agency_id, member_body, db=self.db, user=user)),
            ("team_remove", remove_team),
        ]

    def invoke_all(self, agency_id, user):
        results = {}
        for label, fn in self.operational_calls(agency_id, user):
            results[label] = fn()
        return results

    def assert_all_denied(self, agency_id, user, detail=None):
        for label, fn in self.operational_calls(agency_id, user):
            with self.assertRaises(HTTPException, msg=label) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, 403, label)
            if detail is not None:
                self.assertEqual(ctx.exception.detail, detail, label)


class ActiveAgencyAccessTests(AgencyOperationalBase):
    def test_active_owner_can_access_all_operational_endpoints(self):
        agency = self.seed_agency("Active")
        owner = self.agency_user(agency.id)
        self.seed_operational_data(agency.id)

        results = self.invoke_all(agency.id, owner)

        self.assertEqual(results["stats"]["total_packages"], 1)
        self.assertEqual(results["stats"]["active_bookings"], 1)
        self.assertEqual(results["analytics"].total_packages, 1)
        self.assertEqual(len(results["reviews"]), 1)
        self.assertEqual(len(results["customers"]), 1)
        self.assertEqual(results["team_add"].email, f"member-{agency.id}@example.com")
        self.assertEqual(results["team_remove"], {"message": "Removed"})

    def test_availability_upsert_then_list_round_trips(self):
        agency = self.seed_agency("Active")
        owner = self.agency_user(agency.id)

        row = agencies.upsert_availability(
            agency.id,
            schemas.AgencyAvailabilityUpsertRequest(date="2026-06-01", is_blocked=True, capacity_override=5),
            db=self.db,
            user=owner,
        )
        self.assertTrue(row.is_blocked)
        self.assertEqual(row.capacity_override, 5)

        listed = agencies.list_availability(
            agency.id, start="2026-06-01", end="2026-06-02", db=self.db, user=owner
        )
        self.assertEqual([r.date.isoformat() for r in listed], ["2026-06-01"])


class NonActiveAgencyDeniedTests(AgencyOperationalBase):
    def test_pending_owner_is_denied_all_operational_endpoints(self):
        agency = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
        owner = self.agency_user(agency.id)
        self.assert_all_denied(agency.id, owner, detail="Agency is not active")

    def test_rejected_suspended_deleted_are_denied(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                agency = self.seed_agency("Inactive", status_value)
                owner = self.agency_user(agency.id)
                self.assert_all_denied(agency.id, owner, detail="Agency is not active")

    def test_non_active_agency_is_denied_even_with_owned_operational_data(self):
        # Data exists for the agency, but a pending status still forbids access.
        agency = self.seed_agency("Pending Data", models.AgencyStatus.PENDING.value)
        owner = self.agency_user(agency.id)
        self.seed_operational_data(agency.id)

        with self.assertRaises(HTTPException) as ctx:
            agencies.get_agency_stats(agency.id, db=self.db, user=owner)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Agency is not active")


class OwnershipIsolationTests(AgencyOperationalBase):
    def test_active_agency_cannot_operate_on_another_active_agency(self):
        owner_agency = self.seed_agency("Owner", models.AgencyStatus.ACTIVE.value)
        other_agency = self.seed_agency("Other", models.AgencyStatus.ACTIVE.value)
        owner = self.agency_user(owner_agency.id)

        self.assert_all_denied(other_agency.id, owner, detail="Not allowed")

    def test_agency_without_link_is_denied(self):
        agency = self.seed_agency("Target", models.AgencyStatus.ACTIVE.value)
        orphan = self.seed_user("orphan@example.com", models.UserRole.AGENCY)

        self.assert_all_denied(agency.id, orphan, detail="Agency access required")

    def test_customer_is_denied_all_operational_endpoints(self):
        agency = self.seed_agency("Target", models.AgencyStatus.ACTIVE.value)
        customer = self.customer_user()

        self.assert_all_denied(agency.id, customer, detail="Agency access required")


class AdminAccessPreservedTests(AgencyOperationalBase):
    def test_admin_can_access_all_operational_endpoints(self):
        agency = self.seed_agency("Any", models.AgencyStatus.PENDING.value)
        admin = self.admin_user()
        self.seed_operational_data(agency.id)

        results = self.invoke_all(agency.id, admin)

        self.assertEqual(results["stats"]["total_packages"], 1)
        self.assertEqual(len(results["reviews"]), 1)
        self.assertEqual(results["team_remove"], {"message": "Removed"})

    def test_admin_gets_404_for_missing_agency(self):
        admin = self.admin_user()
        with self.assertRaises(HTTPException) as ctx:
            agencies.get_agency_stats(987654, db=self.db, user=admin)
        self.assertEqual(ctx.exception.status_code, 404)


class OnboardingProfileTests(AgencyOperationalBase):
    def test_pending_owner_can_still_edit_self_profile(self):
        agency = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
        owner = self.agency_user(agency.id)

        updated = agencies.update_agency(
            agency.id, schemas.AgencyUpdate(description="updated by pending owner"), db=self.db, user=owner
        )

        self.assertEqual(updated.description, "updated by pending owner")
        self.assertEqual(updated.status, models.AgencyStatus.PENDING.value)

    def test_pending_owner_cannot_edit_admin_subscription_field(self):
        agency = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
        owner = self.agency_user(agency.id)

        with self.assertRaises(HTTPException) as ctx:
            agencies.update_agency(
                agency.id, schemas.AgencyUpdate(subscription_status="active"), db=self.db, user=owner
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_pending_owner_cannot_operate_on_other_agency_profile(self):
        own = self.seed_agency("Own", models.AgencyStatus.PENDING.value)
        other = self.seed_agency("Other", models.AgencyStatus.ACTIVE.value)
        owner = self.agency_user(own.id)

        with self.assertRaises(HTTPException) as ctx:
            agencies.update_agency(other.id, schemas.AgencyUpdate(description="x"), db=self.db, user=owner)
        self.assertEqual(ctx.exception.status_code, 403)


class AdminOnlyEndpointTests(AgencyOperationalBase):
    def test_count_agencies_is_admin_only(self):
        self.seed_agency("A")
        admin = self.admin_user()
        self.assertEqual(agencies.count_agencies(user=admin, db=self.db), {"total": 1})

        owner = self.agency_user(self.db.query(models.Agency).first().id)
        with self.assertRaises(HTTPException) as ctx:
            agencies.count_agencies(user=owner, db=self.db)
        self.assertEqual(ctx.exception.status_code, 403)

        customer = self.customer_user()
        with self.assertRaises(HTTPException) as ctx:
            agencies.count_agencies(user=customer, db=self.db)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_create_agency_is_admin_only(self):
        owner_agency = self.seed_agency("A")
        owner = self.agency_user(owner_agency.id)
        body = schemas.AgencyCreate(name="New", description="d", contact_email="new@example.com")

        with self.assertRaises(HTTPException) as ctx:
            agencies.create_agency(body, db=self.db, user=owner)
        self.assertEqual(ctx.exception.status_code, 403)

        admin = self.admin_user()
        created = agencies.create_agency(body, db=self.db, user=admin)
        self.assertEqual(created.name, "New")

    def test_list_agency_applications_is_admin_only(self):
        admin = self.admin_user()
        self.assertEqual(agencies.list_agency_applications(db=self.db, user=admin), [])

        owner_agency = self.seed_agency("A")
        owner = self.agency_user(owner_agency.id)
        with self.assertRaises(HTTPException) as ctx:
            agencies.list_agency_applications(db=self.db, user=owner)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_application_approve_and_reject_are_admin_only(self):
        owner_agency = self.seed_agency("A")
        owner = self.agency_user(owner_agency.id)
        for handler in (agencies.approve_agency_application, agencies.reject_agency_application):
            with self.assertRaises(HTTPException) as ctx:
                handler(1, db=self.db, user=owner)
            self.assertEqual(ctx.exception.status_code, 403)

    def test_delete_agency_is_admin_only(self):
        agency = self.seed_agency("A", models.AgencyStatus.ACTIVE.value)
        owner = self.agency_user(agency.id)

        with self.assertRaises(HTTPException) as ctx:
            agencies.delete_agency(agency.id, db=self.db, user=owner)
        self.assertEqual(ctx.exception.status_code, 403)
        # The agency is untouched after the rejected call.
        self.db.refresh(agency)
        self.assertEqual(agency.status, models.AgencyStatus.ACTIVE.value)


class PublicEndpointTests(AgencyOperationalBase):
    def test_public_routes_have_no_auth_dependency(self):
        for path, method in (("/", "GET"), ("/{agency_id}", "GET"), ("/apply", "POST")):
            with self.subTest(path=path, method=method):
                route = find_route(path, method)
                self.assertNotIn(deps.get_current_user, dependency_calls(route.dependant))

    def test_get_agencies_is_public(self):
        self.seed_agency("A", models.AgencyStatus.ACTIVE.value)
        self.seed_agency("B", models.AgencyStatus.ACTIVE.value)
        listed = agencies.get_agencies(skip=0, limit=100, db=self.db)
        self.assertEqual(len(listed), 2)

    def test_get_agency_is_public(self):
        agency = self.seed_agency("A", models.AgencyStatus.ACTIVE.value)
        found = agencies.get_agency(agency.id, db=self.db)
        self.assertEqual(found.id, agency.id)


class PublicAgencyExposureTests(AgencyOperationalBase):
    """Phase 4 regression tests for the public agency API data exposure fix.

    Anonymous callers must only ever see ``active`` agencies and must never
    receive internal / business fields, while admins keep full visibility.
    """

    INTERNAL_FIELDS = ("tax_vat_info", "subscription_status", "custom_trip_requests_enabled")

    # -- public listing is active-only -----------------------------------
    def test_anonymous_listing_returns_only_active_agencies(self):
        self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        for status_value in NON_ACTIVE_STATUSES:
            self.seed_agency("NonActive", status_value)

        listed = agencies.get_agencies(skip=0, limit=100, db=self.db)

        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].status, models.AgencyStatus.ACTIVE.value)

    def test_anonymous_listing_pagination_applies_after_filter(self):
        for _ in range(3):
            self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        for status_value in NON_ACTIVE_STATUSES:
            self.seed_agency("NonActive", status_value)

        page = agencies.get_agencies(skip=1, limit=1, db=self.db)

        self.assertEqual(len(page), 1)
        self.assertEqual(page[0].status, models.AgencyStatus.ACTIVE.value)

    # -- public detail 404s for every non-active status ------------------
    def test_anonymous_detail_404_for_non_active_agencies(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                agency = self.seed_agency("NonActive", status_value)
                with self.assertRaises(HTTPException) as ctx:
                    agencies.get_agency(agency.id, db=self.db)
                self.assertEqual(ctx.exception.status_code, 404)

    def test_anonymous_detail_returns_active_agency(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        found = agencies.get_agency(agency.id, db=self.db)
        self.assertEqual(found.id, agency.id)

    # -- public responses omit internal / business fields ----------------
    def test_public_schema_excludes_internal_fields(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        agency.tax_vat_info = "VAT-123456"
        agency.subscription_status = models.AgencySubscriptionStatus.TRIAL
        agency.custom_trip_requests_enabled = True
        self.db.commit()

        serialized = schemas.AgencyPublic.model_validate(agency).model_dump()

        for field in self.INTERNAL_FIELDS:
            self.assertNotIn(field, serialized)

    def test_public_endpoints_serialize_with_public_schema(self):
        # The response models are the anonymous-safe projection, so the internal
        # fields cannot be serialized to an unauthenticated caller even if the
        # ORM object carries them.
        for path in ("/", "/{agency_id}"):
            with self.subTest(path=path):
                model = find_route(path, "GET").response_model
                if typing.get_origin(model) is list:
                    model = typing.get_args(model)[0]
                self.assertIs(model, schemas.AgencyPublic)

    def test_public_schema_keeps_fields_required_by_public_consumers(self):
        # The marketplace company page renders these fields; the public projection
        # must keep them so existing functionality is not broken.
        fields = schemas.AgencyPublic.model_fields
        for field in (
            "id",
            "name",
            "description",
            "website",
            "contact_email",
            "phone_number",
            "country",
            "office_address",
            "status",
            "countries_served",
            "cities_served",
        ):
            with self.subTest(field=field):
                self.assertIn(field, fields)

    # -- admin listing / detail are properly gated -----------------------
    def test_admin_routes_require_authentication_dependency(self):
        for path in ("/admin/", "/admin/{agency_id}", "/me"):
            with self.subTest(path=path):
                route = find_route(path, "GET")
                self.assertIn(deps.get_current_user, dependency_calls(route.dependant))

    def test_anonymous_and_non_admin_cannot_access_admin_endpoints(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        customer = self.customer_user()

        for handler, args in (
            (agencies.admin_list_agencies, ()),
            (agencies.admin_get_agency, (agency.id,)),
        ):
            with self.subTest(handler=handler.__name__):
                with self.assertRaises(HTTPException) as ctx:
                    handler(*args, db=self.db, user=customer)
                self.assertEqual(ctx.exception.status_code, 403)

    # -- admins see every canonical status -------------------------------
    def test_admin_can_list_and_retrieve_all_agency_statuses(self):
        admin = self.admin_user()
        status_values = [member.value for member in models.AgencyStatus]
        for status_value in status_values:
            self.seed_agency("A", status_value)

        listed = agencies.admin_list_agencies(skip=0, limit=100, db=self.db, user=admin)

        self.assertEqual(len(listed), len(status_values))
        self.assertEqual({a.status for a in listed}, set(status_values))
        for agency in listed:
            with self.subTest(status=agency.status):
                found = agencies.admin_get_agency(agency.id, db=self.db, user=admin)
                self.assertEqual(found.id, agency.id)

    def test_admin_listing_preserves_pagination(self):
        admin = self.admin_user()
        for _ in range(3):
            self.seed_agency("A", models.AgencyStatus.PENDING.value)

        page = agencies.admin_list_agencies(skip=1, limit=1, db=self.db, user=admin)

        self.assertEqual(len(page), 1)

    def test_admin_schema_exposes_internal_fields(self):
        # The admin projection keeps the internal fields the admin UI manages.
        fields = schemas.Agency.model_fields
        for field in self.INTERNAL_FIELDS:
            with self.subTest(field=field):
                self.assertIn(field, fields)

    # -- agency self-service keeps working -------------------------------
    def test_show_me_returns_own_agency_at_any_status(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                agency = self.seed_agency("Mine", status_value)
                owner = self.agency_user(agency.id)
                found = agencies.get_my_agency(db=self.db, user=owner)
                self.assertEqual(found.id, agency.id)

    def test_show_me_rejects_non_agency_users(self):
        customer = self.customer_user()
        with self.assertRaises(HTTPException) as ctx:
            agencies.get_my_agency(db=self.db, user=customer)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_show_me_is_admin_excluded(self):
        # ``/me`` is the agency self-service endpoint; an admin without an agency
        # binding is rejected just like any other non-agency caller.
        admin = self.admin_user()
        with self.assertRaises(HTTPException) as ctx:
            agencies.get_my_agency(db=self.db, user=admin)
        self.assertEqual(ctx.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
