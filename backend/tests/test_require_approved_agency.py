"""Focused tests for the shared ``require_approved_agency`` dependency (Step 5).

The dependency is strictly agency-only: it resolves the calling agency user's own
*active* agency and rejects everyone else (including admins) with HTTP 403. It is
not wired into any router yet (endpoint integration is Step 6).

Run with:
    backend/.venv/Scripts/python.exe tests/test_require_approved_agency.py
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, deps, models  # noqa: E402
from app.database import Base  # noqa: E402

PASSWORD = "StrongPass1"


def stub_user(role, agency_id):
    """A user-like object whose ``role``/``agency_id`` may hold enum *or* string values."""
    return SimpleNamespace(role=role, agency_id=agency_id)


def stub_agency(agency_id, status, name="Stub Agency"):
    """An agency-like object whose ``status`` may hold an enum *or* string value."""
    return SimpleNamespace(id=agency_id, status=status, name=name)


class _StubQuery:
    """Minimal query stub returning a pre-set agency, ignoring the filter."""

    def __init__(self, agency):
        self._agency = agency

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._agency


class _StubDB:
    """Query stub whose result is deliberately *not* the user's linked agency."""

    def __init__(self, agency):
        self._agency = agency

    def query(self, *args, **kwargs):
        return _StubQuery(self._agency)


class RequireApprovedAgencyBase(unittest.TestCase):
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

    def call(self, user, db=None):
        return deps.require_approved_agency(user=user, db=db or self.db)

    def assert_forbidden(self, user, detail=None, db=None):
        with self.assertRaises(HTTPException) as ctx:
            self.call(user, db=db)
        self.assertEqual(ctx.exception.status_code, 403, "expected HTTP 403")
        if detail is not None:
            self.assertEqual(ctx.exception.detail, detail)
        return ctx.exception


class ActiveAgencySuccessTests(RequireApprovedAgencyBase):
    def test_active_agency_user_returns_owned_agency(self):
        agency = self.seed_agency(status=models.AgencyStatus.ACTIVE.value)
        user = self.agency_user(agency.id)
        result = self.call(user)
        self.assertIsInstance(result, models.Agency)
        self.assertEqual(result.id, agency.id)

    def test_active_agency_with_enum_status_is_accepted(self):
        # ``AgencyStatus`` members are not storable in the plain-String DB column,
        # so verify enum tolerance through a lightweight agency stub.
        user = stub_user(models.UserRole.AGENCY, 7)
        agency = stub_agency(7, models.AgencyStatus.ACTIVE)
        result = self.call(user, db=_StubDB(agency))
        self.assertIs(result, agency)

    def test_active_agency_with_mixed_case_whitespace_status_is_accepted(self):
        agency = self.seed_agency(status="  ACTIVE  ")
        user = self.agency_user(agency.id)
        result = self.call(user)
        self.assertEqual(result.id, agency.id)


class RejectedStatusTests(RequireApprovedAgencyBase):
    def test_pending_agency_is_rejected(self):
        agency = self.seed_agency(status=models.AgencyStatus.PENDING.value)
        user = self.agency_user(agency.id)
        self.assert_forbidden(user, detail="Agency is not active")

    def test_rejected_agency_is_rejected(self):
        agency = self.seed_agency(status=models.AgencyStatus.REJECTED.value)
        user = self.agency_user(agency.id)
        self.assert_forbidden(user, detail="Agency is not active")

    def test_suspended_agency_is_rejected(self):
        agency = self.seed_agency(status=models.AgencyStatus.SUSPENDED.value)
        user = self.agency_user(agency.id)
        self.assert_forbidden(user, detail="Agency is not active")

    def test_deleted_agency_is_rejected(self):
        agency = self.seed_agency(status=models.AgencyStatus.DELETED.value)
        user = self.agency_user(agency.id)
        self.assert_forbidden(user, detail="Agency is not active")

    def test_enum_status_pending_is_rejected(self):
        user = stub_user(models.UserRole.AGENCY, 8)
        agency = stub_agency(8, models.AgencyStatus.PENDING)
        self.assert_forbidden(user, detail="Agency is not active", db=_StubDB(agency))

    def test_legacy_approved_status_is_rejected(self):
        agency = self.seed_agency(status="approved")
        user = self.agency_user(agency.id)
        self.assert_forbidden(user, detail="Agency is not active")

    def test_blank_status_is_rejected(self):
        agency = self.seed_agency(status="")
        user = self.agency_user(agency.id)
        self.assert_forbidden(user, detail="Agency is not active")


class MissingOrMismatchedAgencyTests(RequireApprovedAgencyBase):
    def test_missing_agency_id_is_rejected(self):
        user = self.seed_user("agency-no-link@example.com", models.UserRole.AGENCY, agency_id=None)
        self.assert_forbidden(user, detail="Agency access required")

    def test_nonexistent_referenced_agency_is_rejected(self):
        user = self.agency_user(999999)
        self.assert_forbidden(user, detail="Agency access required")

    def test_ownership_mismatch_is_rejected(self):
        # The user is linked to one agency while the query returns another; the
        # ownership guard must reject even though the returned row is active.
        owned = self.seed_agency(status=models.AgencyStatus.ACTIVE.value)
        other = self.seed_agency(status=models.AgencyStatus.ACTIVE.value)
        user = self.agency_user(owned.id)
        self.assert_forbidden(user, detail="Agency access required", db=_StubDB(other))


class NonAgencyAndAdminTests(RequireApprovedAgencyBase):
    def test_customer_user_is_rejected(self):
        agency = self.seed_agency()
        user = self.seed_user("customer@example.com", models.UserRole.USER, agency_id=agency.id)
        self.assert_forbidden(user, detail="Agency access required")

    def test_admin_is_rejected_by_agency_only_dependency(self):
        agency = self.seed_agency()
        user = self.seed_user("admin@example.com", models.UserRole.ADMIN, agency_id=agency.id)
        self.assert_forbidden(user, detail="Agency access required")

    def test_user_without_role_is_rejected(self):
        agency = self.seed_agency()
        user = self.seed_user("norole@example.com", None, agency_id=agency.id)
        self.assert_forbidden(user, detail="Agency access required")

    def test_string_role_value_is_accepted(self):
        # A raw-string role is not storable in the ``Enum(UserRole)`` column, so
        # verify string tolerance through a lightweight user stub.
        user = stub_user("agency", 9)
        agency = stub_agency(9, models.AgencyStatus.ACTIVE.value)
        result = self.call(user, db=_StubDB(agency))
        self.assertIs(result, agency)


class OwnershipPredicateTests(unittest.TestCase):
    """Unit coverage for the reusable ownership predicate."""

    def test_matches_when_ids_equal(self):
        user = models.User(email="u@example.com", hashed_password="x", role=models.UserRole.AGENCY, agency_id=5)
        agency = models.Agency(name="A", status="active")
        agency.id = 5
        self.assertTrue(deps._user_owns_agency(user, agency))

    def test_false_on_mismatch(self):
        user = models.User(email="u@example.com", hashed_password="x", role=models.UserRole.AGENCY, agency_id=5)
        agency = models.Agency(name="A", status="active")
        agency.id = 6
        self.assertFalse(deps._user_owns_agency(user, agency))

    def test_false_when_agency_missing(self):
        user = models.User(email="u@example.com", hashed_password="x", role=models.UserRole.AGENCY, agency_id=5)
        self.assertFalse(deps._user_owns_agency(user, None))

    def test_false_when_user_has_no_agency_id(self):
        user = models.User(email="u@example.com", hashed_password="x", role=models.UserRole.AGENCY, agency_id=None)
        agency = models.Agency(name="A", status="active")
        agency.id = 5
        self.assertFalse(deps._user_owns_agency(user, agency))


if __name__ == "__main__":
    unittest.main()
