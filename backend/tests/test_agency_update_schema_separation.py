"""Step 7 tests: agency update schema separation & mass-assignment security.

Covers ``PUT /agencies/{agency_id}`` (``agencies.update_agency``) after the schema
split into ``AgencySelfUpdate`` / ``AgencyAdminUpdate`` / compatibility
``AgencyUpdate``. It proves that an agency user can edit only legitimate profile /
onboarding fields and can never self-escalate ``status``, ``subscription_status``
or ``custom_trip_requests_enabled``, while an admin keeps the explicit
administrative capabilities without arbitrary model mass assignment.

A real in-memory SQLite database is used (no hosted/production connection) and the
router handlers are invoked directly in-process.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies  # noqa: E402

PASSWORD = "StrongPass1"
PRIVILEGED_FIELDS = {"status", "subscription_status", "custom_trip_requests_enabled"}
SELF_FIELDS = {
    "name",
    "description",
    "website",
    "contact_email",
    "phone_number",
    "country",
    "office_address",
    "tax_vat_info",
    "countries_served",
    "cities_served",
}


def _enum_value(value):
    return getattr(value, "value", value)


# Canonical vocabularies are read from the models so the tests stay in sync with
# the single source of truth (no invented values).
CANONICAL_STATUSES = [member.value for member in models.AgencyStatus]
CANONICAL_SUBSCRIPTION_STATUSES = [member.value for member in models.AgencySubscriptionStatus]


class AgencyUpdateBase(unittest.TestCase):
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

    def agency_user(self, agency_id):
        return self.seed_user(
            f"agency-{agency_id}@example.com", models.UserRole.AGENCY, agency_id=agency_id
        )

    def admin_user(self):
        return self.seed_user("admin@example.com", models.UserRole.ADMIN)

    def customer_user(self):
        return self.seed_user("customer@example.com", models.UserRole.USER)


class SchemaPolicyTests(unittest.TestCase):
    def test_self_update_schema_has_only_self_editable_fields(self):
        self.assertEqual(set(schemas.AgencySelfUpdate.model_fields), SELF_FIELDS)
        for forbidden in PRIVILEGED_FIELDS | {"id", "created_at", "agency_id", "user_id"}:
            self.assertNotIn(forbidden, schemas.AgencySelfUpdate.model_fields)

    def test_admin_update_schema_adds_exactly_the_privileged_fields(self):
        added = set(schemas.AgencyAdminUpdate.model_fields) - set(
            schemas.AgencySelfUpdate.model_fields
        )
        self.assertEqual(added, PRIVILEGED_FIELDS)

    def test_body_schema_stays_a_compatible_superset(self):
        # The request-body schema the running clients send today must still parse.
        parsed = schemas.AgencyUpdate.model_validate(
            {
                "name": "n",
                "description": "d",
                "status": "active",
                "subscription_status": "active",
                "custom_trip_requests_enabled": True,
                "country": "AZ",
                "countries_served": "AZ",
                "cities_served": "Baku",
            }
        )
        self.assertEqual(
            set(parsed.model_dump(exclude_unset=True)),
            {
                "name",
                "description",
                "status",
                "subscription_status",
                "custom_trip_requests_enabled",
                "country",
                "countries_served",
                "cities_served",
            },
        )

    def test_undeclared_and_system_fields_are_ignored_by_the_body_schema(self):
        # Documented policy: fields not declared by the schema (including system
        # managed ``id`` / ``created_at``) are ignored, never applied.
        parsed = schemas.AgencyUpdate.model_validate(
            {"name": "n", "id": 99, "created_at": "2020-01-01T00:00:00", "agency_id": 7}
        )
        self.assertEqual(set(parsed.model_dump(exclude_unset=True)), {"name"})


class AgencySelfUpdateTests(AgencyUpdateBase):
    def test_agency_can_update_allowed_profile_fields(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        owner = self.agency_user(agency.id)

        body = schemas.AgencyUpdate(
            name="Renamed",
            description="new desc",
            website="https://x.example",
            contact_email="c@example.com",
            phone_number="+1",
            country="AZ",
            office_address="addr",
            tax_vat_info="VAT",
            countries_served="AZ",
            cities_served="Baku",
        )
        updated = agencies.update_agency(agency.id, body, db=self.db, user=owner)

        self.assertEqual(updated.name, "Renamed")
        self.assertEqual(updated.description, "new desc")
        self.assertEqual(updated.website, "https://x.example")
        self.assertEqual(updated.contact_email, "c@example.com")
        self.assertEqual(updated.phone_number, "+1")
        self.assertEqual(updated.country, "AZ")
        self.assertEqual(updated.office_address, "addr")
        self.assertEqual(updated.tax_vat_info, "VAT")
        self.assertEqual(updated.countries_served, "AZ")
        self.assertEqual(updated.cities_served, "Baku")
        # Privileged values are never touched by a self-service profile update.
        self.assertEqual(updated.status, models.AgencyStatus.ACTIVE.value)
        self.assertFalse(bool(updated.custom_trip_requests_enabled))

    def test_pending_agency_can_complete_profile_updates(self):
        agency = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
        owner = self.agency_user(agency.id)

        body = schemas.AgencyUpdate(description="onboarding", country="AZ", office_address="addr")
        updated = agencies.update_agency(agency.id, body, db=self.db, user=owner)

        self.assertEqual(updated.description, "onboarding")
        self.assertEqual(updated.country, "AZ")
        # Onboarding edits never promote the agency.
        self.assertEqual(updated.status, models.AgencyStatus.PENDING.value)

    def test_agency_cannot_escalate_status_to_active(self):
        agency = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
        owner = self.agency_user(agency.id)

        with self.assertRaises(HTTPException) as ctx:
            agencies.update_agency(
                agency.id, schemas.AgencyUpdate(status="active"), db=self.db, user=owner
            )
        self.assertEqual(ctx.exception.status_code, 403)

        self.db.refresh(agency)
        self.assertEqual(agency.status, models.AgencyStatus.PENDING.value)

    def test_agency_cannot_set_status_to_rejected_or_suspended(self):
        for target in (models.AgencyStatus.REJECTED.value, models.AgencyStatus.SUSPENDED.value):
            with self.subTest(status=target):
                agency = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
                owner = self.agency_user(agency.id)

                with self.assertRaises(HTTPException) as ctx:
                    agencies.update_agency(
                        agency.id, schemas.AgencyUpdate(status=target), db=self.db, user=owner
                    )
                self.assertEqual(ctx.exception.status_code, 403)

                self.db.refresh(agency)
                self.assertEqual(agency.status, models.AgencyStatus.PENDING.value)

    def test_agency_cannot_enable_custom_trip_requests(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        owner = self.agency_user(agency.id)

        with self.assertRaises(HTTPException) as ctx:
            agencies.update_agency(
                agency.id,
                schemas.AgencyUpdate(custom_trip_requests_enabled=True),
                db=self.db,
                user=owner,
            )
        self.assertEqual(ctx.exception.status_code, 403)

        self.db.refresh(agency)
        self.assertFalse(bool(agency.custom_trip_requests_enabled))

    def test_agency_cannot_change_subscription_status(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        owner = self.agency_user(agency.id)
        before = _enum_value(agency.subscription_status)

        with self.assertRaises(HTTPException) as ctx:
            agencies.update_agency(
                agency.id,
                schemas.AgencyUpdate(subscription_status="active"),
                db=self.db,
                user=owner,
            )
        self.assertEqual(ctx.exception.status_code, 403)

        self.db.refresh(agency)
        self.assertEqual(_enum_value(agency.subscription_status), before)

    def test_forbidden_field_rejects_whole_request_without_partial_write(self):
        agency = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
        agency.description = "original"
        self.db.commit()
        owner = self.agency_user(agency.id)

        with self.assertRaises(HTTPException) as ctx:
            agencies.update_agency(
                agency.id,
                schemas.AgencyUpdate(description="hijacked", status="active"),
                db=self.db,
                user=owner,
            )
        self.assertEqual(ctx.exception.status_code, 403)

        self.db.refresh(agency)
        self.assertEqual(agency.description, "original")
        self.assertEqual(agency.status, models.AgencyStatus.PENDING.value)

    def test_agency_cannot_modify_agency_id_or_ownership(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        other = self.seed_agency("Other", models.AgencyStatus.PENDING.value)
        owner = self.agency_user(agency.id)

        # agency_id / ownership are not part of the update contract at all.
        self.assertNotIn("agency_id", schemas.AgencyUpdate.model_fields)
        body = schemas.AgencyUpdate.model_validate({"name": "kept", "agency_id": other.id})
        updated = agencies.update_agency(agency.id, body, db=self.db, user=owner)

        self.assertEqual(updated.id, agency.id)
        self.db.refresh(other)
        self.assertEqual(other.name.startswith("Other"), True)
        self.db.refresh(owner)
        self.assertEqual(owner.agency_id, agency.id)

    def test_cross_agency_update_is_denied(self):
        own = self.seed_agency("Own", models.AgencyStatus.PENDING.value)
        other = self.seed_agency("Other", models.AgencyStatus.ACTIVE.value)
        owner = self.agency_user(own.id)

        with self.assertRaises(HTTPException) as ctx:
            agencies.update_agency(
                other.id, schemas.AgencyUpdate(description="x"), db=self.db, user=owner
            )
        self.assertEqual(ctx.exception.status_code, 403)

        self.db.refresh(other)
        self.assertNotEqual(other.description, "x")

    def test_customer_cannot_use_the_agency_update_endpoint(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        customer = self.customer_user()

        with self.assertRaises(HTTPException) as ctx:
            agencies.update_agency(
                agency.id, schemas.AgencyUpdate(description="x"), db=self.db, user=customer
            )
        self.assertEqual(ctx.exception.status_code, 403)


class AgencyAdminUpdateTests(AgencyUpdateBase):
    def test_admin_can_update_status(self):
        # The generic endpoint only performs the suspend transition; activation of a
        # pending agency goes through the application approval workflow instead.
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        admin = self.admin_user()

        updated = agencies.update_agency(
            agency.id, schemas.AgencyUpdate(status="suspended"), db=self.db, user=admin
        )
        self.assertEqual(updated.status, models.AgencyStatus.SUSPENDED.value)

    def test_admin_can_update_subscription_status(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        admin = self.admin_user()

        updated = agencies.update_agency(
            agency.id, schemas.AgencyUpdate(subscription_status="expired"), db=self.db, user=admin
        )
        self.assertEqual(_enum_value(updated.subscription_status), "expired")

    def test_admin_can_enable_and_disable_custom_trip_requests(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        admin = self.admin_user()

        enabled = agencies.update_agency(
            agency.id,
            schemas.AgencyUpdate(custom_trip_requests_enabled=True),
            db=self.db,
            user=admin,
        )
        self.assertTrue(bool(enabled.custom_trip_requests_enabled))

        disabled = agencies.update_agency(
            agency.id,
            schemas.AgencyUpdate(custom_trip_requests_enabled=False),
            db=self.db,
            user=admin,
        )
        self.assertFalse(bool(disabled.custom_trip_requests_enabled))

    def test_admin_can_update_profile_and_privileged_fields_together(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        admin = self.admin_user()

        updated = agencies.update_agency(
            agency.id,
            schemas.AgencyUpdate(description="by admin", status="suspended"),
            db=self.db,
            user=admin,
        )
        self.assertEqual(updated.description, "by admin")
        self.assertEqual(updated.status, models.AgencyStatus.SUSPENDED.value)

    def test_admin_cannot_mass_assign_system_fields(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        admin = self.admin_user()

        body = schemas.AgencyUpdate.model_validate(
            {"id": 424242, "created_at": "1999-01-01T00:00:00", "name": "safe"}
        )
        updated = agencies.update_agency(agency.id, body, db=self.db, user=admin)

        self.assertEqual(updated.id, agency.id)
        self.assertEqual(updated.name, "safe")


class CompatibilityTests(AgencyUpdateBase):
    def test_frontend_agency_profile_save_payload_still_works(self):
        agency = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
        owner = self.agency_user(agency.id)

        # Exactly the fields the agency dashboard "save" sends today.
        body = schemas.AgencyUpdate.model_validate(
            {
                "name": "A",
                "description": "d",
                "website": "https://a.example",
                "contact_email": "a@example.com",
                "phone_number": "123",
                "country": "AZ",
                "office_address": "addr",
                "tax_vat_info": "vat",
            }
        )
        updated = agencies.update_agency(agency.id, body, db=self.db, user=owner)
        self.assertEqual(updated.description, "d")
        self.assertEqual(updated.status, models.AgencyStatus.PENDING.value)

    def test_frontend_admin_status_payload_still_works(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        admin = self.admin_user()

        # Exactly the payload the admin dashboard "set status" sends today.
        body = schemas.AgencyUpdate.model_validate({"status": "suspended"})
        updated = agencies.update_agency(agency.id, body, db=self.db, user=admin)
        self.assertEqual(updated.status, models.AgencyStatus.SUSPENDED.value)

    def test_admin_registration_and_approval_workflow_is_unchanged(self):
        agency = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
        applicant = self.seed_user("applicant@example.com", models.UserRole.USER)
        application = models.AgencyApplication(
            user_id=applicant.id,
            agency_id=agency.id,
            agency_name="A",
            company_email="apply@example.com",
            phone_number="1",
            country="AZ",
            office_address="addr",
            tax_vat_info="vat",
            status=models.AgencyApplicationStatus.PENDING,
        )
        self.db.add(application)
        self.db.commit()
        self.db.refresh(application)

        admin = self.admin_user()
        agencies.approve_agency_application(application.id, db=self.db, user=admin)

        self.db.refresh(agency)
        self.db.refresh(applicant)
        self.assertEqual(agency.status, models.AgencyStatus.ACTIVE.value)
        self.assertEqual(applicant.agency_id, agency.id)
        self.assertEqual(applicant.role, models.UserRole.AGENCY)


class StatusVocabularyValidationTests(unittest.TestCase):
    """The privileged vocabularies must be locked to the canonical model enums."""

    def test_canonical_status_values_are_accepted(self):
        for value in CANONICAL_STATUSES:
            with self.subTest(value=value):
                parsed = schemas.AgencyUpdate(status=value)
                self.assertEqual(parsed.status, value)
                self.assertEqual(parsed.model_dump(exclude_unset=True), {"status": value})
                self.assertEqual(schemas.AgencyAdminUpdate(status=value).status, value)

    def test_legacy_and_invalid_status_values_are_rejected(self):
        for value in ("approved", "inactive", "bogus", "", "   ", "ACTIVE", "Pending", " active "):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    schemas.AgencyUpdate(status=value)

    def test_explicit_null_status_is_rejected(self):
        with self.assertRaises(ValidationError):
            schemas.AgencyUpdate(status=None)
        with self.assertRaises(ValidationError):
            schemas.AgencyAdminUpdate(status=None)

    def test_omitted_status_is_left_unset(self):
        self.assertEqual(schemas.AgencyUpdate().model_dump(exclude_unset=True), {})
        self.assertEqual(
            schemas.AgencyUpdate(description="x").model_dump(exclude_unset=True),
            {"description": "x"},
        )

    def test_canonical_subscription_status_values_are_accepted(self):
        for value in CANONICAL_SUBSCRIPTION_STATUSES:
            with self.subTest(value=value):
                self.assertEqual(
                    schemas.AgencyUpdate(subscription_status=value).model_dump(exclude_unset=True),
                    {"subscription_status": value},
                )

    def test_invalid_subscription_status_is_rejected(self):
        for value in ("bogus", "", " ", "trial ", "ACTIVE"):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    schemas.AgencyUpdate(subscription_status=value)
        with self.assertRaises(ValidationError):
            schemas.AgencyUpdate(subscription_status=None)

    def test_validation_applies_to_both_admin_and_body_schemas(self):
        for schema_cls in (schemas.AgencyAdminUpdate, schemas.AgencyUpdate):
            with self.subTest(schema=schema_cls.__name__):
                with self.assertRaises(ValidationError):
                    schema_cls(status="inactive")
                with self.assertRaises(ValidationError):
                    schema_cls(status=None)
                self.assertEqual(schema_cls(status="suspended").status, "suspended")

    def test_body_schema_inherits_admin_validators(self):
        # Guards against a future refactor silently detaching the body schema.
        self.assertTrue(issubclass(schemas.AgencyUpdate, schemas.AgencyAdminUpdate))


class AdminStatusPersistenceRegressionTests(AgencyUpdateBase):
    """End-to-end handler behaviour for the new canonical-only validation."""

    def test_admin_can_persist_status_via_allowed_transitions(self):
        admin = self.admin_user()
        persisted = set()
        for from_status, to_status in sorted(agencies._ALLOWED_AGENCY_STATUS_TRANSITIONS):
            with self.subTest(transition=f"{from_status}->{to_status}"):
                agency = self.seed_agency("A", from_status)
                updated = agencies.update_agency(
                    agency.id, schemas.AgencyUpdate(status=to_status), db=self.db, user=admin
                )
                self.assertEqual(updated.status, to_status)
                persisted.add(to_status)

        # The generic endpoint only exposes suspend / restore: it can persist the
        # ``active`` and ``suspended`` target states and nothing else. ``pending``,
        # ``rejected`` and ``deleted`` are reachable only through the dedicated
        # application / deletion workflows.
        self.assertEqual(
            persisted,
            {models.AgencyStatus.ACTIVE.value, models.AgencyStatus.SUSPENDED.value},
        )

    def test_admin_omitted_fields_remain_unchanged(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        agency.subscription_status = models.AgencySubscriptionStatus.EXPIRED
        self.db.commit()
        admin = self.admin_user()

        updated = agencies.update_agency(
            agency.id, schemas.AgencyUpdate(description="only desc"), db=self.db, user=admin
        )
        self.assertEqual(updated.description, "only desc")
        self.assertEqual(updated.status, models.AgencyStatus.ACTIVE.value)
        self.assertEqual(_enum_value(updated.subscription_status), "expired")
        self.assertFalse(bool(updated.custom_trip_requests_enabled))

    def test_admin_can_persist_canonical_subscription_status(self):
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        admin = self.admin_user()

        updated = agencies.update_agency(
            agency.id, schemas.AgencyUpdate(subscription_status="suspended"), db=self.db, user=admin
        )
        self.assertEqual(_enum_value(updated.subscription_status), "suspended")

    def test_admin_legacy_status_payload_is_rejected_before_write(self):
        # "inactive" (the value the admin UI currently sends to deactivate) is not
        # canonical and must never reach the handler / database.
        agency = self.seed_agency("Active", models.AgencyStatus.ACTIVE.value)
        with self.assertRaises(ValidationError):
            schemas.AgencyUpdate(status="inactive")

        self.db.refresh(agency)
        self.assertEqual(agency.status, models.AgencyStatus.ACTIVE.value)


if __name__ == "__main__":
    unittest.main()

