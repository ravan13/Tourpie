"""Step 9 — agency status transition enforcement tests for ``PUT /agencies/{id}``.

The generic update endpoint is limited to the suspend / restore pair listed in
``agencies._ALLOWED_AGENCY_STATUS_TRANSITIONS``. Every other move is refused with
HTTP 400 and must not partially modify the agency or related records. In
particular the generic endpoint must not bypass the dedicated workflows:

* ``pending -> active``   is only reachable via ``approve_agency_application``
* ``pending -> rejected`` is only reachable via ``reject_agency_application``
* any ``-> deleted``      is only reachable via ``delete_agency`` (with its
  demote / ban / archive side effects)

Run with:
    backend/.venv/Scripts/python.exe tests/test_agency_status_transitions.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies  # noqa: E402

PASSWORD = "StrongPass1"

STATUSES = (
    models.AgencyStatus.PENDING.value,
    models.AgencyStatus.ACTIVE.value,
    models.AgencyStatus.REJECTED.value,
    models.AgencyStatus.SUSPENDED.value,
    models.AgencyStatus.DELETED.value,
)

ALLOWED = agencies._ALLOWED_AGENCY_STATUS_TRANSITIONS


class AgencyTransitionBase(unittest.TestCase):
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
            is_phone_verified=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def seed_agency(self, status, name=None):
        self._seq += 1
        agency = models.Agency(
            name=name or f"Agency {self._seq}",
            contact_email=f"a{self._seq}@example.com",
            status=status,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def custom_trip_agency(self, status):
        # ``agency_id`` equal to the agency id keeps ownership simple.
        agency = self.seed_agency(status)
        owner = self.seed_user(
            f"owner-{agency.id}@example.com", models.UserRole.AGENCY, agency_id=agency.id
        )
        return agency, owner

    def admin(self):
        self._seq += 1
        return self.seed_user(f"admin-{self._seq}@example.com", models.UserRole.ADMIN)

    # -- helpers ----------------------------------------------------------
    def update(self, agency_id, user, **fields):
        return agencies.update_agency(
            agency_id=agency_id, body=schemas.AgencyUpdate(**fields), db=self.db, user=user
        )

    def status_of(self, agency_id):
        self.db.expire_all()
        return self.db.query(models.Agency).filter(models.Agency.id == agency_id).first().status


class AllowedTransitionTests(AgencyTransitionBase):
    # Reuse a fresh agency for each (from, to) pair.
    def test_every_allowed_transition_succeeds(self):
        for from_status, to_status in sorted(ALLOWED):
            with self.subTest(transition=f"{from_status}->{to_status}"):
                agency = self.seed_agency(from_status)
                admin = self.admin()
                result = self.update(agency.id, admin, status=to_status)
                self.assertEqual(result.status, to_status)
                self.assertEqual(self.status_of(agency.id), to_status)

    def test_generic_update_cannot_reach_deleted(self):
        # ``deleted`` is only reachable through the dedicated DELETE workflow, never
        # through the generic status update.
        reachable = {frm for frm, to in ALLOWED if to == models.AgencyStatus.DELETED.value}
        self.assertEqual(reachable, set())

    def test_generic_update_only_exposes_suspend_and_restore(self):
        self.assertEqual(
            ALLOWED,
            {
                (models.AgencyStatus.ACTIVE.value, models.AgencyStatus.SUSPENDED.value),
                (models.AgencyStatus.SUSPENDED.value, models.AgencyStatus.ACTIVE.value),
            },
        )


class RejectedTransitionTests(AgencyTransitionBase):
    def test_every_disallowed_transition_is_rejected(self):
        checked = 0
        for from_status in STATUSES:
            for to_status in STATUSES:
                if (from_status, to_status) in ALLOWED:
                    continue
                checked += 1
                with self.subTest(transition=f"{from_status}->{to_status}"):
                    agency = self.seed_agency(from_status)
                    admin = self.admin()
                    with self.assertRaises(HTTPException) as ctx:
                        self.update(agency.id, admin, status=to_status)
                    self.assertEqual(ctx.exception.status_code, 400)
                    self.assertEqual(self.status_of(agency.id), from_status)
        # 25 combinations total, 8 allowed.
        self.assertEqual(checked, len(STATUSES) ** 2 - len(ALLOWED))

    def test_deleted_to_active_is_rejected(self):
        agency = self.seed_agency(models.AgencyStatus.DELETED.value)
        admin = self.admin()
        with self.assertRaises(HTTPException) as ctx:
            self.update(agency.id, admin, status=models.AgencyStatus.ACTIVE.value)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("deleted", ctx.exception.detail)
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.DELETED.value)

    def test_rejected_to_active_is_rejected(self):
        agency = self.seed_agency(models.AgencyStatus.REJECTED.value)
        admin = self.admin()
        with self.assertRaises(HTTPException) as ctx:
            self.update(agency.id, admin, status=models.AgencyStatus.ACTIVE.value)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.REJECTED.value)

    def test_active_to_pending_is_rejected(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        admin = self.admin()
        with self.assertRaises(HTTPException) as ctx:
            self.update(agency.id, admin, status=models.AgencyStatus.PENDING.value)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.ACTIVE.value)

    def test_deleted_agency_is_terminal(self):
        for to_status in STATUSES:
            with self.subTest(to=to_status):
                agency = self.seed_agency(models.AgencyStatus.DELETED.value)
                admin = self.admin()
                with self.assertRaises(HTTPException):
                    self.update(agency.id, admin, status=to_status)
                self.assertEqual(self.status_of(agency.id), models.AgencyStatus.DELETED.value)


class AuthorizationTests(AgencyTransitionBase):
    def test_agency_owner_cannot_change_status(self):
        agency, owner = self.custom_trip_agency(models.AgencyStatus.ACTIVE.value)
        with self.assertRaises(HTTPException) as ctx:
            self.update(agency.id, owner, status=models.AgencyStatus.SUSPENDED.value)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("status", ctx.exception.detail)
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.ACTIVE.value)

    def test_owner_can_update_profile_while_pending(self):
        agency, owner = self.custom_trip_agency(models.AgencyStatus.PENDING.value)
        result = self.update(agency.id, owner, description="Updated while pending")
        self.assertEqual(result.description, "Updated while pending")
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.PENDING.value)


class AdminProfileCompatibilityTests(AgencyTransitionBase):
    def test_admin_profile_update_without_status_is_compatible(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        admin = self.admin()
        result = self.update(agency.id, admin, name="Renamed", description="New")
        self.assertEqual(result.name, "Renamed")
        self.assertEqual(result.description, "New")
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.ACTIVE.value)

    def test_admin_can_also_edit_profile_and_change_status_together(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        admin = self.admin()
        result = self.update(
            agency.id, admin, name="Renamed", status=models.AgencyStatus.SUSPENDED.value
        )
        self.assertEqual(result.name, "Renamed")
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.SUSPENDED.value)


class PartialWriteSafetyTests(AgencyTransitionBase):
    def test_failed_transition_does_not_modify_agency_or_related_records(self):
        agency = self.seed_agency(models.AgencyStatus.DELETED.value, name="Original Agency")
        owner = self.seed_user(
            "owner-del@example.com", models.UserRole.AGENCY, agency_id=agency.id
        )
        admin = self.admin()

        with self.assertRaises(HTTPException) as ctx:
            self.update(
                agency.id, admin, name="Hijacked", status=models.AgencyStatus.ACTIVE.value
            )
        self.assertEqual(ctx.exception.status_code, 400)

        self.db.expire_all()
        refreshed = self.db.query(models.Agency).filter(models.Agency.id == agency.id).first()
        self.assertEqual(refreshed.name, "Original Agency")
        self.assertEqual(refreshed.status, models.AgencyStatus.DELETED.value)
        refreshed_owner = self.db.query(models.User).filter(models.User.id == owner.id).first()
        self.assertEqual(refreshed_owner.role, models.UserRole.AGENCY)
        self.assertEqual(refreshed_owner.agency_id, agency.id)


class DedicatedWorkflowCompatibilityTests(AgencyTransitionBase):
    def seed_application(self, user_id, agency_id, status=models.AgencyApplicationStatus.PENDING):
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

    def test_approval_sets_agency_active(self):
        agency = self.seed_agency(models.AgencyStatus.PENDING.value)
        applicant = self.seed_user("applicant@example.com", models.UserRole.USER)
        application = self.seed_application(applicant.id, agency.id)

        agencies.approve_agency_application(application_id=application.id, db=self.db, user=self.admin())

        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.ACTIVE.value)

    def test_rejection_sets_agency_rejected(self):
        agency = self.seed_agency(models.AgencyStatus.PENDING.value)
        applicant = self.seed_user("applicant2@example.com", models.UserRole.USER)
        application = self.seed_application(applicant.id, agency.id)

        agencies.reject_agency_application(
            application_id=application.id, reason="incomplete", db=self.db, user=self.admin()
        )

        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.REJECTED.value)

    def test_delete_flow_still_bans_and_demotes(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        owner = self.seed_user("owner-del2@example.com", models.UserRole.AGENCY, agency_id=agency.id)

        result = agencies.delete_agency(agency_id=agency.id, db=self.db, user=self.admin())

        self.assertEqual(result, {"message": "deleted"})
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.DELETED.value)
        self.db.refresh(owner)
        self.assertIsNone(owner.agency_id)
        self.assertEqual(owner.role, models.UserRole.USER)
        self.assertTrue(owner.is_banned)

    def test_suspend_then_restore_then_suspend_via_generic_update(self):
        agency = self.seed_agency(models.AgencyStatus.ACTIVE.value)
        admin = self.admin()
        self.update(agency.id, admin, status=models.AgencyStatus.SUSPENDED.value)
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.SUSPENDED.value)
        self.update(agency.id, admin, status=models.AgencyStatus.ACTIVE.value)
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.ACTIVE.value)
        self.update(agency.id, admin, status=models.AgencyStatus.SUSPENDED.value)
        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.SUSPENDED.value)


class GenericUpdateCannotBypassWorkflowsTests(AgencyTransitionBase):
    """Regression: the generic PUT must never stand in for the approval, rejection
    or deletion workflows, and must leave their side effects untouched on failure."""

    def seed_application(self, user_id, agency_id, status=models.AgencyApplicationStatus.PENDING):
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

    def seed_package(self, agency_id):
        package = models.Package(title="Trip", price=100.0, status="active", agency_id=agency_id)
        self.db.add(package)
        self.db.commit()
        self.db.refresh(package)
        return package

    def test_generic_update_cannot_activate_pending_agency(self):
        agency = self.seed_agency(models.AgencyStatus.PENDING.value)
        applicant = self.seed_user(
            f"applicant-{agency.id}@example.com", models.UserRole.AGENCY, agency_id=agency.id
        )
        application = self.seed_application(applicant.id, agency.id)
        admin = self.admin()

        with self.assertRaises(HTTPException) as ctx:
            self.update(agency.id, admin, status=models.AgencyStatus.ACTIVE.value)
        self.assertEqual(ctx.exception.status_code, 400)

        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.PENDING.value)
        self.db.expire_all()
        refreshed = (
            self.db.query(models.AgencyApplication)
            .filter(models.AgencyApplication.id == application.id)
            .first()
        )
        # The approval workflow was never executed: the application is still pending
        # and unstamped, so no user/role promotion happened either.
        self.assertEqual(refreshed.status, models.AgencyApplicationStatus.PENDING)
        self.assertIsNone(refreshed.reviewed_at)
        self.assertIsNone(refreshed.reviewed_by_user_id)

    def test_generic_update_cannot_reject_pending_agency(self):
        agency = self.seed_agency(models.AgencyStatus.PENDING.value)
        applicant = self.seed_user(
            f"applicant-r-{agency.id}@example.com", models.UserRole.AGENCY, agency_id=agency.id
        )
        application = self.seed_application(applicant.id, agency.id)
        admin = self.admin()

        with self.assertRaises(HTTPException) as ctx:
            self.update(agency.id, admin, status=models.AgencyStatus.REJECTED.value)
        self.assertEqual(ctx.exception.status_code, 400)

        self.assertEqual(self.status_of(agency.id), models.AgencyStatus.PENDING.value)
        self.db.expire_all()
        refreshed = (
            self.db.query(models.AgencyApplication)
            .filter(models.AgencyApplication.id == application.id)
            .first()
        )
        self.assertEqual(refreshed.status, models.AgencyApplicationStatus.PENDING)
        self.assertIsNone(refreshed.rejection_reason)

    def test_generic_update_cannot_delete_agency_or_run_deletion_side_effects(self):
        for from_status in STATUSES:
            if from_status == models.AgencyStatus.DELETED.value:
                continue  # terminal; a deleted agency is covered by other tests
            with self.subTest(from_status=from_status):
                agency = self.seed_agency(from_status)
                owner = self.seed_user(
                    f"owner-x-{agency.id}@example.com",
                    models.UserRole.AGENCY,
                    agency_id=agency.id,
                )
                package = self.seed_package(agency.id)
                admin = self.admin()

                with self.assertRaises(HTTPException) as ctx:
                    self.update(agency.id, admin, status=models.AgencyStatus.DELETED.value)
                self.assertEqual(ctx.exception.status_code, 400)

                self.assertEqual(self.status_of(agency.id), from_status)
                self.db.expire_all()
                refreshed_owner = (
                    self.db.query(models.User).filter(models.User.id == owner.id).first()
                )
                self.assertEqual(refreshed_owner.role, models.UserRole.AGENCY)
                self.assertEqual(refreshed_owner.agency_id, agency.id)
                self.assertFalse(bool(refreshed_owner.is_banned))
                refreshed_pkg = (
                    self.db.query(models.Package).filter(models.Package.id == package.id).first()
                )
                self.assertEqual(refreshed_pkg.status, "active")
                self.assertIsNone(refreshed_pkg.archived_at)


if __name__ == "__main__":
    unittest.main(verbosity=2)
