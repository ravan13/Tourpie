"""Sprint 3.5 tests: ``AgencyAvailability.capacity_override`` validation.

The agency-scope availability write (``POST /agencies/{id}/availability``) now
validates ``capacity_override`` through the same helper the package-scope write
uses (``packages._validate_capacity_override``), so both availability scopes
behave identically:

  * the value must be an integer (``null`` is preserved as "no override");
  * booleans are rejected even though ``bool`` is an ``int`` subclass;
  * negative values are rejected;
  * values above ``PACKAGE_AVAILABILITY_MAX_CAPACITY`` (1,000,000) are rejected;
  * an invalid override leaves no partial row behind.

Note on the request boundary: ``capacity_override`` is typed ``Optional[int]``,
so Pydantic runs first (identically for the package and agency scopes) and
coerces ``true``/``"5"`` to ``1``/``5`` while rejecting a fractional ``1.5``.
The type checks below therefore exercise the shared helper directly, exactly as
``test_package_availability.py`` does, while the endpoint tests cover the values
that reach the helper unchanged (``null``, ``0``, positive, negative, oversized).

A real in-memory SQLite database is used (no hosted/production connection) and
the router handler is invoked directly in-process.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies, packages  # noqa: E402

PASSWORD = "StrongPass1"


class AgencyAvailabilityCapacityBase(unittest.TestCase):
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
        self.agency = self.seed_agency("Capacity")
        self.owner = self.seed_agency_user(self.agency.id)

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

    def seed_agency_user(self, agency_id):
        return self.seed_user(
            f"agency-{agency_id}@example.com", models.UserRole.AGENCY, agency_id=agency_id
        )

    # -- invocation helpers ----------------------------------------------
    def upsert(self, date_str, capacity, is_blocked=None):
        body = schemas.AgencyAvailabilityUpsertRequest(
            date=date_str, is_blocked=is_blocked, capacity_override=capacity
        )
        return agencies.upsert_availability(
            self.agency.id, body, db=self.db, user=self.owner
        )

    def rows(self):
        return (
            self.db.query(models.AgencyAvailability)
            .filter(models.AgencyAvailability.agency_id == self.agency.id)
            .all()
        )

    def assert_http(self, status_code, detail, fn):
        with self.assertRaises(HTTPException) as ctx:
            fn()
        self.assertEqual(ctx.exception.status_code, status_code)
        if detail is not None:
            self.assertEqual(ctx.exception.detail, detail)
        return ctx.exception


class CapacityOverrideValidationTests(AgencyAvailabilityCapacityBase):
    def test_null_override_is_preserved(self):
        row = self.upsert("2026-07-01", capacity=None, is_blocked=True)
        self.assertIsNone(row.capacity_override)
        self.assertTrue(row.is_blocked)

    def test_zero_override_is_allowed(self):
        row = self.upsert("2026-07-02", capacity=0)
        self.assertEqual(row.capacity_override, 0)

    def test_positive_override_is_stored(self):
        row = self.upsert("2026-07-03", capacity=250)
        self.assertEqual(row.capacity_override, 250)

    def test_maximum_override_is_accepted(self):
        max_capacity = schemas.PACKAGE_AVAILABILITY_MAX_CAPACITY
        row = self.upsert("2026-07-04", capacity=max_capacity)
        self.assertEqual(row.capacity_override, max_capacity)

    def test_negative_override_is_rejected(self):
        self.assert_http(
            400,
            "Capacity override cannot be negative",
            lambda: self.upsert("2026-07-08", capacity=-1),
        )

    def test_oversized_override_is_rejected(self):
        self.assert_http(
            400,
            "Capacity override is too large",
            lambda: self.upsert(
                "2026-07-09", capacity=schemas.PACKAGE_AVAILABILITY_MAX_CAPACITY + 1
            ),
        )

    def test_invalid_override_leaves_no_row(self):
        self.assert_http(
            400,
            "Capacity override cannot be negative",
            lambda: self.upsert("2026-07-10", capacity=-2),
        )
        self.assertEqual(self.rows(), [])

    def test_agency_scope_reuses_the_package_validation_helper(self):
        # Both availability scopes must validate through the same helper so the
        # accepted/rejected value set can never drift between them.
        self.assertIs(agencies._validate_capacity_override, packages._validate_capacity_override)

    def test_validate_capacity_override_helper(self):
        # Direct helper coverage of the type rules that Pydantic would otherwise
        # pre-empt (``bool`` coerces to ``int``; a numeric string coerces to int).
        self.assertIsNone(packages._validate_capacity_override(None))
        self.assertEqual(packages._validate_capacity_override(0), 0)
        self.assertEqual(packages._validate_capacity_override(250), 250)
        self.assert_http(400, "Invalid capacity override", lambda: packages._validate_capacity_override(1.5))
        self.assert_http(400, "Invalid capacity override", lambda: packages._validate_capacity_override(True))
        self.assert_http(400, "Invalid capacity override", lambda: packages._validate_capacity_override(False))
        self.assert_http(400, "Invalid capacity override", lambda: packages._validate_capacity_override("5"))
        self.assert_http(
            400, "Capacity override cannot be negative", lambda: packages._validate_capacity_override(-3)
        )
        self.assert_http(
            400,
            "Capacity override is too large",
            lambda: packages._validate_capacity_override(schemas.PACKAGE_AVAILABILITY_MAX_CAPACITY + 1),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
