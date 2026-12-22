"""Focused tests for the Step 2 agency status workflow normalization.

Covers:
  * new agency creation defaults to ``pending``
  * POST /agencies/apply creates the agency with status ``pending``
  * admin approval sets the agency status to ``active``
  * admin rejection sets the agency status to ``rejected``
  * agency deletion sets the agency status to ``deleted``
  * AgencyApplication status vocabulary is unchanged

Run with:
    backend/.venv/Scripts/python.exe tests/test_agency_status_workflow.py
    (or: python -m unittest discover -s tests -t tests)
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies  # noqa: E402

PASSWORD = "StrongPass1!"


class AgencyStatusWorkflowBase(unittest.TestCase):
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

    def make_admin(self):
        admin = models.User(
            email="admin@example.com",
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name="Admin",
            role=models.UserRole.ADMIN,
        )
        self.db.add(admin)
        self.db.commit()
        self.db.refresh(admin)
        return admin

    def make_applicant(self):
        self._seq += 1
        applicant = models.User(
            email=f"applicant{self._seq}@example.com",
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name="Applicant",
            role=models.UserRole.AGENCY,
        )
        self.db.add(applicant)
        self.db.commit()
        self.db.refresh(applicant)
        return applicant

    def make_agency(self, status=None):
        self._seq += 1
        kwargs = {
            "name": f"Agency {self._seq}",
            "contact_email": f"agency{self._seq}@example.com",
        }
        if status is not None:
            kwargs["status"] = status
        agency = models.Agency(**kwargs)
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def make_application(self, agency, applicant):
        self._seq += 1
        application = models.AgencyApplication(
            user_id=applicant.id,
            agency_id=agency.id,
            agency_name=agency.name,
            company_email=f"agency{self._seq}@example.com",
            phone_number="+994501234567",
            country="AZ",
            office_address="Street 1",
            tax_vat_info="VAT123",
            status=models.AgencyApplicationStatus.PENDING,
        )
        self.db.add(application)
        self.db.commit()
        self.db.refresh(application)
        return application


class TestAgencyCreationStatus(AgencyStatusWorkflowBase):
    def test_new_agency_defaults_to_pending(self):
        agency = self.make_agency()
        self.assertEqual(agency.status, models.AgencyStatus.PENDING.value)
        self.assertEqual(agency.status, "pending")

    def test_apply_creates_pending_agency(self):
        with mock.patch.object(auth, "send_email_with_meta", return_value={"provider": "debug"}), \
                mock.patch.object(auth, "send_sms", return_value=None):
            agencies.apply_as_agency(
                agency_name="Brand New Agency",
                company_email="brandnew@example.com",
                phone_number="+994501112233",
                country="AZ",
                office_address="Street 1",
                tax_vat_info="VAT123",
                password=PASSWORD,
                website=None,
                language="en",
                business_license=None,
                tourism_certificate=None,
                id_verification=None,
                db=self.db,
            )

        agency = (
            self.db.query(models.Agency)
            .filter(models.Agency.name == "Brand New Agency")
            .first()
        )
        self.assertIsNotNone(agency)
        self.assertEqual(agency.status, "pending")
        self.assertEqual(agency.status, models.AgencyStatus.PENDING.value)


class TestAgencyDecisionStatus(AgencyStatusWorkflowBase):
    def test_approval_sets_agency_active(self):
        admin = self.make_admin()
        agency = self.make_agency(status=models.AgencyStatus.PENDING.value)
        application = self.make_application(agency, self.make_applicant())

        agencies.approve_agency_application(
            application_id=application.id, db=self.db, user=admin
        )

        self.db.refresh(agency)
        self.db.refresh(application)
        self.assertEqual(agency.status, "active")
        self.assertEqual(agency.status, models.AgencyStatus.ACTIVE.value)

    def test_rejection_sets_agency_rejected(self):
        admin = self.make_admin()
        agency = self.make_agency(status=models.AgencyStatus.PENDING.value)
        application = self.make_application(agency, self.make_applicant())

        agencies.reject_agency_application(
            application_id=application.id, reason="incomplete", db=self.db, user=admin
        )

        self.db.refresh(agency)
        self.db.refresh(application)
        self.assertEqual(agency.status, "rejected")
        self.assertEqual(agency.status, models.AgencyStatus.REJECTED.value)

    def test_deletion_sets_agency_deleted(self):
        admin = self.make_admin()
        agency = self.make_agency(status=models.AgencyStatus.ACTIVE.value)

        agencies.delete_agency(agency_id=agency.id, db=self.db, user=admin)

        self.db.refresh(agency)
        self.assertEqual(agency.status, "deleted")
        self.assertEqual(agency.status, models.AgencyStatus.DELETED.value)
        self.assertTrue(agency.name.startswith("deleted_agency_"))


class TestApplicationStatusUnchanged(AgencyStatusWorkflowBase):
    def test_application_status_vocabulary_is_unchanged(self):
        self.assertEqual(models.AgencyApplicationStatus.PENDING.value, "pending_verification")
        self.assertEqual(models.AgencyApplicationStatus.APPROVED.value, "approved")
        self.assertEqual(models.AgencyApplicationStatus.REJECTED.value, "rejected")

    def test_approval_keeps_application_approved(self):
        admin = self.make_admin()
        agency = self.make_agency(status=models.AgencyStatus.PENDING.value)
        application = self.make_application(agency, self.make_applicant())

        agencies.approve_agency_application(
            application_id=application.id, db=self.db, user=admin
        )

        self.db.refresh(application)
        self.assertEqual(application.status, models.AgencyApplicationStatus.APPROVED)
        self.assertEqual(application.status.value, "approved")

    def test_rejection_keeps_application_rejected(self):
        admin = self.make_admin()
        agency = self.make_agency(status=models.AgencyStatus.PENDING.value)
        application = self.make_application(agency, self.make_applicant())

        agencies.reject_agency_application(
            application_id=application.id, reason="nope", db=self.db, user=admin
        )

        self.db.refresh(application)
        self.assertEqual(application.status, models.AgencyApplicationStatus.REJECTED)
        self.assertEqual(application.status.value, "rejected")


if __name__ == "__main__":
    unittest.main()
