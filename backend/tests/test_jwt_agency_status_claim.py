"""Step 8 — JWT ``agency_status`` claim alignment tests.

The access-token issuer (``users._issue_access_token_for_user``) derives the
``agency_status`` claim from the authoritative ``Agency.status`` column and may
only emit canonical ``AgencyStatus`` values (``pending`` / ``active`` /
``rejected`` / ``suspended`` / ``deleted``). The legacy ``"approved"`` fallback
and the use of ``AgencyApplication.status`` as the claim source are removed.

Covered behaviour:

  * canonical claim for every agency status;
  * missing agency link / dangling agency id never emits a misleading value;
  * the claim is sourced from the Agency row, not the latest application;
  * a stale token cannot bypass the DB-backed agency authorization;
  * deleted-agency ban/role-demotion stays compatible;
  * admin and customer claims are unchanged;
  * refresh re-issues the claim from the current DB status;
  * no path ever emits the legacy ``"approved"`` value.

A real in-memory SQLite database is used (no hosted/production connection) and
the handlers are invoked directly in-process.

Run with:
    backend/.venv/Scripts/python.exe tests/test_jwt_agency_status_claim.py
"""

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, deps, models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies, users  # noqa: E402

PASSWORD = "StrongPass1"

CANONICAL_STATUSES = (
    models.AgencyStatus.PENDING.value,
    models.AgencyStatus.ACTIVE.value,
    models.AgencyStatus.REJECTED.value,
    models.AgencyStatus.SUSPENDED.value,
    models.AgencyStatus.DELETED.value,
)

# Vocabulary that must never appear as an ``agency_status`` claim value.
LEGACY_VALUES = ("approved", "inactive", "pending_verification")


class _FakeRequest:
    """Minimal ``Request`` stand-in exposing only what the issuer reads."""

    def __init__(self, user_agent=None, client_host="127.0.0.1"):
        self.headers = {"user-agent": user_agent} if user_agent else {}
        self.client = SimpleNamespace(host=client_host)


class JwtAgencyStatusBase(unittest.TestCase):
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
    def seed_user(self, email, role, agency_id=None, *, phone_verified=True):
        user = models.User(
            email=email,
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name=email.split("@")[0],
            role=role,
            agency_id=agency_id,
            is_verified=True,
            is_email_verified=True,
            is_phone_verified=phone_verified,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def seed_agency(self, status=models.AgencyStatus.ACTIVE.value):
        self._seq += 1
        agency = models.Agency(
            name=f"Agency {self._seq}",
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

    # -- issuer helper ----------------------------------------------------
    def issue_token(self, user, *, request=None):
        response = users._issue_access_token_for_user(
            db=self.db, user=user, request=request or _FakeRequest()
        )
        payload = auth.decode_access_token(response["access_token"])
        self.assertIsNotNone(payload, "issued token must decode")
        return payload


class CanonicalAgencyStatusClaimTests(JwtAgencyStatusBase):
    def test_active_agency_emits_active(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        payload = self.issue_token(self.agency_user(agency.id))
        self.assertEqual(payload["agency_status"], "active")
        self.assertEqual(payload["agency_id"], agency.id)

    def test_pending_agency_emits_pending(self):
        agency = self.seed_agency(models.AgencyStatus.PENDING.value)
        payload = self.issue_token(self.agency_user(agency.id))
        self.assertEqual(payload["agency_status"], "pending")

    def test_rejected_agency_emits_rejected(self):
        agency = self.seed_agency(models.AgencyStatus.REJECTED.value)
        payload = self.issue_token(self.agency_user(agency.id))
        self.assertEqual(payload["agency_status"], "rejected")

    def test_suspended_agency_emits_suspended(self):
        agency = self.seed_agency(models.AgencyStatus.SUSPENDED.value)
        payload = self.issue_token(self.agency_user(agency.id))
        self.assertEqual(payload["agency_status"], "suspended")

    def test_deleted_agency_emits_deleted_when_link_remains(self):
        # A deleted agency whose user link still exists must report ``deleted``.
        agency = self.seed_agency(models.AgencyStatus.DELETED.value)
        payload = self.issue_token(self.agency_user(agency.id))
        self.assertEqual(payload["agency_status"], "deleted")

    def test_mixed_case_status_is_normalized(self):
        agency = self.seed_agency("  ACTIVE  ")
        payload = self.issue_token(self.agency_user(agency.id))
        self.assertEqual(payload["agency_status"], "active")


class MissingAgencyClaimTests(JwtAgencyStatusBase):
    def test_missing_agency_link_does_not_emit_active(self):
        user = self.seed_user("agency-nolink@example.com", models.UserRole.AGENCY, agency_id=None)
        payload = self.issue_token(user)
        self.assertIsNone(payload.get("agency_status"))
        self.assertNotEqual(payload.get("agency_status"), "active")
        self.assertNotEqual(payload.get("agency_status"), "approved")

    def test_dangling_agency_id_does_not_emit_active(self):
        # The user references an agency id with no matching row.
        user = self.seed_user("agency-dangling@example.com", models.UserRole.AGENCY, agency_id=424242)
        payload = self.issue_token(user)
        self.assertIsNone(payload.get("agency_status"))
        self.assertNotIn(payload.get("agency_status"), ("active", "approved"))


class ClaimSourceOfTruthTests(JwtAgencyStatusBase):
    def seed_application(self, user_id, agency_id, status):
        application = models.AgencyApplication(
            user_id=user_id,
            agency_id=agency_id,
            agency_name="Applicant Co",
            company_email="applicant@example.com",
            phone_number="+15550000000",
            country="USA",
            office_address="1 Main St",
            tax_vat_info="VAT",
            status=status,
        )
        self.db.add(application)
        self.db.commit()
        self.db.refresh(application)
        return application

    def test_claim_ignores_latest_application_status(self):
        # Active agency + rejected application: the claim must follow the Agency row.
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        user = self.agency_user(agency.id)
        self.seed_application(user.id, agency.id, models.AgencyApplicationStatus.REJECTED)

        payload = self.issue_token(user)

        self.assertEqual(payload["agency_status"], "active")
        self.assertNotEqual(payload["agency_status"], "rejected")

    def test_claim_ignores_approved_application_for_pending_agency(self):
        # Pending agency + approved application: the claim must still be ``pending``.
        agency = self.seed_agency(models.AgencyStatus.PENDING.value)
        user = self.agency_user(agency.id)
        self.seed_application(user.id, agency.id, models.AgencyApplicationStatus.APPROVED)

        payload = self.issue_token(user)

        self.assertEqual(payload["agency_status"], "pending")
        self.assertNotEqual(payload["agency_status"], "approved")

    def test_legacy_status_value_is_not_emitted(self):
        # A stale/non-canonical DB value must never surface in the claim.
        agency = self.seed_agency("approved")
        payload = self.issue_token(self.agency_user(agency.id))
        self.assertIsNone(payload.get("agency_status"))
        self.assertNotEqual(payload.get("agency_status"), "approved")

    def test_only_canonical_values_are_emitted(self):
        for status_value in CANONICAL_STATUSES:
            with self.subTest(status=status_value):
                agency = self.seed_agency(status_value)
                payload = self.issue_token(self.agency_user(agency.id))
                self.assertEqual(payload["agency_status"], status_value)
                self.assertIn(payload["agency_status"], CANONICAL_STATUSES)


class ClaimIsInformationalTests(JwtAgencyStatusBase):
    def test_stale_token_cannot_bypass_db_authorization_after_suspension(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        user = self.agency_user(agency.id)
        payload = self.issue_token(user)
        self.assertEqual(payload["agency_status"], "active")

        # Status changes after the token was issued; the claim stays stale.
        agency.status = models.AgencyStatus.SUSPENDED.value
        self.db.commit()
        self.db.refresh(user)

        with self.assertRaises(HTTPException) as ctx:
            deps.require_approved_agency(user=user, db=self.db)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Agency is not active")

    def test_stale_token_cannot_bypass_db_authorization_after_rejection(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        user = self.agency_user(agency.id)
        self.issue_token(user)

        agency.status = models.AgencyStatus.REJECTED.value
        self.db.commit()
        self.db.refresh(user)

        with self.assertRaises(HTTPException) as ctx:
            deps.require_approved_agency(user=user, db=self.db)
        self.assertEqual(ctx.exception.status_code, 403)


class DeletedAgencyCompatibilityTests(JwtAgencyStatusBase):
    def test_delete_agency_bans_and_demotes_owner_then_token_has_no_agency_claim(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        owner = self.agency_user(agency.id)
        admin = self.admin_user()

        result = agencies.delete_agency(agency.id, db=self.db, user=admin)
        self.assertEqual(result, {"message": "deleted"})

        self.db.refresh(owner)
        self.assertIsNone(owner.agency_id)
        self.assertEqual(owner.role, models.UserRole.USER)
        self.assertTrue(owner.is_banned)
        self.assertIsNone(owner.banned_until)
        self.db.refresh(agency)
        self.assertEqual(agency.status, models.AgencyStatus.DELETED.value)

        # A token minted after deletion is a plain customer token.
        payload = self.issue_token(owner)
        self.assertEqual(payload["role"], "user")
        self.assertNotIn("agency_status", payload)
        self.assertNotIn("agency_id", payload)


class AdminCustomerCompatibilityTests(JwtAgencyStatusBase):
    def test_admin_token_has_no_agency_claims(self):
        payload = self.issue_token(self.admin_user())
        self.assertEqual(payload["role"], "admin")
        self.assertNotIn("agency_status", payload)
        self.assertNotIn("agency_id", payload)

    def test_customer_token_has_no_agency_claims(self):
        payload = self.issue_token(self.customer_user())
        self.assertEqual(payload["role"], "user")
        self.assertNotIn("agency_status", payload)
        self.assertNotIn("agency_id", payload)

    def test_admin_linked_to_agency_still_has_no_agency_claims(self):
        # The claim is role-gated: even an admin linked to an agency gets none.
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        admin = self.seed_user("admin-linked@example.com", models.UserRole.ADMIN, agency_id=agency.id)
        payload = self.issue_token(admin)
        self.assertEqual(payload["role"], "admin")
        self.assertNotIn("agency_status", payload)


class RefreshReissuesFromDatabaseTests(JwtAgencyStatusBase):
    def refresh(self, user):
        response = users.refresh_access_token(
            request=_FakeRequest(),
            current_user=user,
            payload={},
            db=self.db,
        )
        payload = auth.decode_access_token(response["access_token"])
        self.assertIsNotNone(payload)
        return payload

    def test_refresh_after_suspension_reflects_current_status(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        user = self.agency_user(agency.id)
        self.assertEqual(self.issue_token(user)["agency_status"], "active")

        agency.status = models.AgencyStatus.SUSPENDED.value
        self.db.commit()

        self.assertEqual(self.refresh(user)["agency_status"], "suspended")

    def test_refresh_after_rejection_reflects_current_status(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        user = self.agency_user(agency.id)

        agency.status = models.AgencyStatus.REJECTED.value
        self.db.commit()

        self.assertEqual(self.refresh(user)["agency_status"], "rejected")


class NoLegacyValueTests(JwtAgencyStatusBase):
    def test_no_issuance_path_emits_legacy_values(self):
        scenarios = []

        for status_value in CANONICAL_STATUSES + ("approved", "", "  "):
            agency = self.seed_agency(status_value)
            scenarios.append(self.agency_user(agency.id))

        # Missing link and dangling reference.
        scenarios.append(
            self.seed_user("nolink@example.com", models.UserRole.AGENCY, agency_id=None)
        )
        scenarios.append(
            self.seed_user("dangling@example.com", models.UserRole.AGENCY, agency_id=999999)
        )
        scenarios.append(self.admin_user())
        scenarios.append(self.customer_user())

        for user in scenarios:
            with self.subTest(email=user.email):
                payload = self.issue_token(user)
                value = payload.get("agency_status")
                for legacy in LEGACY_VALUES:
                    self.assertNotEqual(value, legacy)


if __name__ == "__main__":
    unittest.main(verbosity=2)
