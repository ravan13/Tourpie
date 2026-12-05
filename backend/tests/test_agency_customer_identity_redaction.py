"""Focused tests for agency customer identity redaction (Privacy 2B-3).

``agencies.list_customers`` joins the customers who booked an agency's packages
and used to return each one's raw email. An anonymized (deleted) account keeps its
row, so its synthetic ``deleted+<id>@example.invalid`` address leaked to the
agency. Phase 2B-3 redacts that address to ``None`` while leaving the pseudonymous
``user_id`` and the operational figures intact.

A real in-memory SQLite database is used (no hosted/production connection) and the
router handler is invoked directly in-process, so the grouped SQL query the
endpoint actually runs is exercised.

Run with:
    backend/.venv/Scripts/python.exe tests/test_agency_customer_identity_redaction.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies, users  # noqa: E402

PASSWORD = "StrongPass1"


class AgencyCustomerRedactionBase(unittest.TestCase):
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
    def seed_user(self, email, role, agency_id=None, is_banned=False, banned_reason=None):
        user = models.User(
            email=email,
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name=email.split("@")[0],
            role=role,
            agency_id=agency_id,
            is_verified=True,
            is_email_verified=True,
            is_banned=is_banned,
            banned_reason=banned_reason,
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

    def seed_booking(self, customer, agency_id, price=250.0):
        package = models.Package(title="Alpine", description="d", price=1000.0, agency_id=agency_id)
        self.db.add(package)
        self.db.commit()
        self.db.refresh(package)
        self.db.add(
            models.Booking(
                user_id=customer.id, package_id=package.id, total_price=price, status="confirmed"
            )
        )
        self.db.commit()
        return package

    def owner(self, agency_id):
        return self.seed_user(f"owner-{agency_id}@example.com", models.UserRole.AGENCY, agency_id=agency_id)


class AnonymizedCustomerRedactionTests(AgencyCustomerRedactionBase):
    def test_anonymized_customer_email_is_redacted(self):
        agency = self.seed_agency("Active")
        owner = self.owner(agency.id)
        customer = self.seed_user("buyer@example.com", models.UserRole.USER)
        self.seed_booking(customer, agency.id)
        admin = self.seed_user("admin@example.com", models.UserRole.ADMIN)

        users.admin_delete_user(customer.id, current_user=admin, db=self.db)

        rows = agencies.list_customers(agency.id, db=self.db, user=owner)

        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].email, "the synthetic deleted-account email must not leak")

    def test_pseudonymous_id_and_operational_fields_are_preserved(self):
        agency = self.seed_agency("Active")
        owner = self.owner(agency.id)
        customer = self.seed_user("buyer@example.com", models.UserRole.USER)
        self.seed_booking(customer, agency.id, price=250.0)
        admin = self.seed_user("admin@example.com", models.UserRole.ADMIN)

        users.admin_delete_user(customer.id, current_user=admin, db=self.db)

        rows = agencies.list_customers(agency.id, db=self.db, user=owner)

        self.assertEqual(rows[0].user_id, customer.id)
        self.assertEqual(rows[0].bookings_count, 1)
        self.assertEqual(rows[0].total_spent, 250.0)
        # The synthetic address is not smuggled through any other field.
        for value in (rows[0].full_name,):
            self.assertNotIn("deleted+", str(value or ""))


class NormalCustomerTests(AgencyCustomerRedactionBase):
    def test_normal_customer_retains_original_email(self):
        agency = self.seed_agency("Active")
        owner = self.owner(agency.id)
        customer = self.seed_user("buyer@example.com", models.UserRole.USER)
        self.seed_booking(customer, agency.id)

        rows = agencies.list_customers(agency.id, db=self.db, user=owner)

        self.assertEqual(rows[0].email, "buyer@example.com")
        self.assertEqual(rows[0].user_id, customer.id)
        self.assertEqual(rows[0].bookings_count, 1)

    def test_ordinary_banned_user_is_not_treated_as_anonymized(self):
        agency = self.seed_agency("Active")
        owner = self.owner(agency.id)
        customer = self.seed_user(
            "spammer@example.com",
            models.UserRole.USER,
            is_banned=True,
            banned_reason="spam",
        )
        self.seed_booking(customer, agency.id)

        rows = agencies.list_customers(agency.id, db=self.db, user=owner)

        self.assertEqual(rows[0].email, "spammer@example.com")


class MissingAndEmptyTests(AgencyCustomerRedactionBase):
    def test_no_bookings_returns_empty_list(self):
        agency = self.seed_agency("Active")
        owner = self.owner(agency.id)

        self.assertEqual(agencies.list_customers(agency.id, db=self.db, user=owner), [])

    def test_customer_without_booking_is_not_listed(self):
        agency = self.seed_agency("Active")
        owner = self.owner(agency.id)
        self.seed_user("no-booking@example.com", models.UserRole.USER)

        self.assertEqual(agencies.list_customers(agency.id, db=self.db, user=owner), [])


if __name__ == "__main__":
    unittest.main()
