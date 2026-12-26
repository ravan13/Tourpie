"""Sprint 3.3.3 tests: package availability management and rejection reason.

Covers the per-package availability endpoints (``GET`` / ``PUT`` / ``DELETE``
``/packages/{id}/availability``), the unique ``(package_id, date)`` behaviour,
date/capacity validation, ownership and admin authorization, and the
ownership-protected moderation endpoint ``GET /packages/{id}/moderation``
including rejection-reason privacy on the shared public ``Package`` schema.

A real in-memory SQLite database is used (no hosted/production connection) and
the router handlers are invoked directly in-process, following the conventions
of ``test_package_moderation_workflow.py``.
"""

import datetime
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import packages  # noqa: E402

PASSWORD = "StrongPass1"


class AvailabilityBase(unittest.TestCase):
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

    def seed_package(self, agency_id, title="Package", status="draft", **overrides):
        pkg = models.Package(
            title=title,
            description="d",
            price=100.0,
            status=status,
            destination="Baku",
            duration_days=3,
            capacity=2,
            agency_id=agency_id,
            **overrides,
        )
        self.db.add(pkg)
        self.db.commit()
        self.db.refresh(pkg)
        return pkg

    def admin_user(self):
        return self.seed_user("admin@example.com", models.UserRole.ADMIN)

    def customer_user(self):
        return self.seed_user("customer@example.com", models.UserRole.USER)

    def agency_user(self, agency_id):
        return self.seed_user(
            f"agency-{agency_id}@example.com", models.UserRole.AGENCY, agency_id=agency_id
        )

    def seed_rejection(self, package_id, reason, created_at=None, old_status="pending"):
        log = models.PackageStatusLog(
            package_id=package_id,
            old_status=old_status,
            new_status="rejected",
            reason=reason,
            created_at=created_at or datetime.datetime.now(datetime.timezone.utc),
        )
        self.db.add(log)
        self.db.commit()
        self.db.refresh(log)
        return log

    # -- invocation helpers ----------------------------------------------
    def isolate(self, fn):
        self.db.expunge_all()
        try:
            return fn()
        finally:
            self.db.expunge_all()

    def assert_http(self, status_code, detail, fn):
        with self.assertRaises(HTTPException) as ctx:
            fn()
        self.assertEqual(ctx.exception.status_code, status_code)
        if detail is not None:
            self.assertEqual(ctx.exception.detail, detail)
        return ctx.exception

    def upsert(self, package_id, user, date_str, is_blocked=None, capacity=None):
        body = schemas.PackageAvailabilityUpsertRequest(
            date=date_str, is_blocked=is_blocked, capacity_override=capacity
        )
        return self.isolate(
            lambda: packages.upsert_package_availability(
                package_id, body, user=user, db=self.db
            )
        )

    def rows(self, package_id):
        return (
            self.db.query(models.PackageAvailability)
            .filter(models.PackageAvailability.package_id == package_id)
            .order_by(models.PackageAvailability.date.asc())
            .all()
        )


class AvailabilityCrudTests(AvailabilityBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Owner")
        self.owner = self.agency_user(self.agency.id)
        self.pkg = self.seed_package(self.agency.id)

    def test_upsert_creates_entry(self):
        result = self.upsert(self.pkg.id, self.owner, "2026-03-01", is_blocked=True, capacity=7)
        self.assertEqual(result.package_id, self.pkg.id)
        self.assertEqual(result.date, date(2026, 3, 1))
        self.assertTrue(result.is_blocked)
        self.assertEqual(result.capacity_override, 7)
        self.assertIsNotNone(result.created_at)

    def test_upsert_updates_existing_entry_in_place(self):
        first = self.upsert(self.pkg.id, self.owner, "2026-03-02", is_blocked=False, capacity=3)
        second = self.upsert(self.pkg.id, self.owner, "2026-03-02", is_blocked=True, capacity=11)
        self.assertEqual(first.id, second.id)
        self.assertEqual(len(self.rows(self.pkg.id)), 1)
        self.assertTrue(second.is_blocked)
        self.assertEqual(second.capacity_override, 11)

    def test_repeated_upsert_keeps_a_single_row_per_package_date(self):
        for _ in range(3):
            self.upsert(self.pkg.id, self.owner, "2026-03-03", is_blocked=True, capacity=5)
        self.assertEqual(len(self.rows(self.pkg.id)), 1)

    def test_two_packages_may_share_the_same_date(self):
        other = self.seed_package(self.agency.id, title="Other")
        self.upsert(self.pkg.id, self.owner, "2026-03-04", is_blocked=True)
        self.upsert(other.id, self.owner, "2026-03-04", is_blocked=False)
        self.assertEqual(len(self.rows(self.pkg.id)), 1)
        self.assertEqual(len(self.rows(other.id)), 1)

    def test_zero_capacity_override_is_allowed(self):
        result = self.upsert(self.pkg.id, self.owner, "2026-03-05", capacity=0)
        self.assertEqual(result.capacity_override, 0)

    def test_list_returns_entries_in_date_order(self):
        self.upsert(self.pkg.id, self.owner, "2026-03-08", is_blocked=True)
        self.upsert(self.pkg.id, self.owner, "2026-03-06", is_blocked=False)
        self.upsert(self.pkg.id, self.owner, "2026-03-07", is_blocked=True)
        listed = self.isolate(
            lambda: packages.list_package_availability(
                self.pkg.id, start=None, end=None, user=self.owner, db=self.db
            )
        )
        self.assertEqual([r.date.isoformat() for r in listed], ["2026-03-06", "2026-03-07", "2026-03-08"])

    def test_list_honours_start_and_end_filters(self):
        for day in ("2026-03-10", "2026-03-11", "2026-03-12"):
            self.upsert(self.pkg.id, self.owner, day, is_blocked=True)
        listed = self.isolate(
            lambda: packages.list_package_availability(
                self.pkg.id, start="2026-03-11", end="2026-03-11", user=self.owner, db=self.db
            )
        )
        self.assertEqual([r.date.isoformat() for r in listed], ["2026-03-11"])

    def test_delete_removes_entry(self):
        self.upsert(self.pkg.id, self.owner, "2026-03-20", is_blocked=True)
        result = self.isolate(
            lambda: packages.delete_package_availability(
                self.pkg.id, "2026-03-20", user=self.owner, db=self.db
            )
        )
        self.assertEqual(result, {"message": "Deleted"})
        self.assertEqual(self.rows(self.pkg.id), [])

    def test_delete_missing_entry_is_not_found(self):
        self.assert_http(
            404,
            "Availability entry not found",
            lambda: self.isolate(
                lambda: packages.delete_package_availability(
                    self.pkg.id, "2026-03-21", user=self.owner, db=self.db
                )
            ),
        )

    def test_other_package_entry_is_untouched_by_delete(self):
        other = self.seed_package(self.agency.id, title="Other")
        self.upsert(self.pkg.id, self.owner, "2026-03-22", is_blocked=True)
        self.upsert(other.id, self.owner, "2026-03-22", is_blocked=True)
        self.isolate(
            lambda: packages.delete_package_availability(
                self.pkg.id, "2026-03-22", user=self.owner, db=self.db
            )
        )
        self.assertEqual(len(self.rows(other.id)), 1)


class AvailabilityValidationTests(AvailabilityBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Owner")
        self.owner = self.agency_user(self.agency.id)
        self.pkg = self.seed_package(self.agency.id)

    def test_invalid_date_strings_are_rejected(self):
        for value in ("", "   ", "not-a-date", "2026-13-01", "2026-02-30", "01/02/2026"):
            with self.subTest(value=value):
                self.assert_http(
                    400,
                    "Invalid date",
                    lambda v=value: self.upsert(self.pkg.id, self.owner, v, is_blocked=True),
                )

    def test_parse_availability_date_helper(self):
        self.assertEqual(packages._parse_availability_date(" 2026-01-05 "), date(2026, 1, 5))
        for value in (None, 123, "", "2026-99-99"):
            with self.subTest(value=value):
                self.assert_http(400, "Invalid date", lambda v=value: packages._parse_availability_date(v))

    def test_negative_capacity_is_rejected(self):
        self.assert_http(
            400,
            "Capacity override cannot be negative",
            lambda: self.upsert(self.pkg.id, self.owner, "2026-04-01", capacity=-1),
        )

    def test_oversized_capacity_is_rejected(self):
        self.assert_http(
            400,
            "Capacity override is too large",
            lambda: self.upsert(
                self.pkg.id,
                self.owner,
                "2026-04-02",
                capacity=schemas.PACKAGE_AVAILABILITY_MAX_CAPACITY + 1,
            ),
        )

    def test_validate_capacity_override_helper(self):
        self.assertIsNone(packages._validate_capacity_override(None))
        self.assertEqual(packages._validate_capacity_override(0), 0)
        self.assertEqual(packages._validate_capacity_override(250), 250)
        self.assert_http(400, "Invalid capacity override", lambda: packages._validate_capacity_override(1.5))
        self.assert_http(400, "Invalid capacity override", lambda: packages._validate_capacity_override(True))
        self.assert_http(
            400, "Invalid capacity override", lambda: packages._validate_capacity_override("5")
        )
        self.assert_http(
            400, "Capacity override cannot be negative", lambda: packages._validate_capacity_override(-3)
        )
        self.assert_http(
            400,
            "Capacity override is too large",
            lambda: packages._validate_capacity_override(schemas.PACKAGE_AVAILABILITY_MAX_CAPACITY + 1),
        )

    def test_invalid_capacity_leaves_no_row(self):
        self.assert_http(
            400,
            "Capacity override cannot be negative",
            lambda: self.upsert(self.pkg.id, self.owner, "2026-04-03", capacity=-2),
        )
        self.assertEqual(self.rows(self.pkg.id), [])


class AvailabilityAuthorizationTests(AvailabilityBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Owner")
        self.owner = self.agency_user(self.agency.id)
        self.other_agency = self.seed_agency("Intruder")
        self.intruder = self.agency_user(self.other_agency.id)
        self.pkg = self.seed_package(self.agency.id)

    def test_cross_agency_cannot_write(self):
        self.assert_http(
            403,
            "Not allowed",
            lambda: self.upsert(self.pkg.id, self.intruder, "2026-05-01", is_blocked=True),
        )

    def test_cross_agency_cannot_read(self):
        self.assert_http(
            403,
            "Not allowed",
            lambda: self.isolate(
                lambda: packages.list_package_availability(
                    self.pkg.id, start=None, end=None, user=self.intruder, db=self.db
                )
            ),
        )

    def test_cross_agency_cannot_delete(self):
        self.upsert(self.pkg.id, self.owner, "2026-05-02", is_blocked=True)
        self.assert_http(
            403,
            "Not allowed",
            lambda: self.isolate(
                lambda: packages.delete_package_availability(
                    self.pkg.id, "2026-05-02", user=self.intruder, db=self.db
                )
            ),
        )
        self.assertEqual(len(self.rows(self.pkg.id)), 1)

    def test_non_agency_non_admin_is_denied(self):
        customer = self.customer_user()
        self.assert_http(
            403,
            "Agency access required",
            lambda: self.upsert(self.pkg.id, customer, "2026-05-03", is_blocked=True),
        )

    def test_inactive_agency_is_denied(self):
        pending = self.seed_agency("Pending", models.AgencyStatus.PENDING.value)
        owner = self.agency_user(pending.id)
        pkg = self.seed_package(pending.id)
        self.assert_http(
            403,
            "Agency is not active",
            lambda: self.upsert(pkg.id, owner, "2026-05-04", is_blocked=True),
        )

    def test_missing_package_is_not_found(self):
        self.assert_http(
            404,
            "Package not found",
            lambda: self.upsert(999999, self.owner, "2026-05-05", is_blocked=True),
        )

    def test_admin_can_manage_any_package(self):
        admin = self.admin_user()
        result = self.upsert(self.pkg.id, admin, "2026-05-06", is_blocked=True, capacity=4)
        self.assertTrue(result.is_blocked)
        self.assertEqual(result.capacity_override, 4)
        self.assertEqual(len(self.rows(self.pkg.id)), 1)


class ModerationTests(AvailabilityBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Owner")
        self.owner = self.agency_user(self.agency.id)
        self.other_agency = self.seed_agency("Intruder")
        self.intruder = self.agency_user(self.other_agency.id)
        self.pkg = self.seed_package(self.agency.id, status="rejected")

    def moderation(self, package_id, user):
        return self.isolate(
            lambda: packages.get_package_moderation(package_id, user=user, db=self.db)
        )

    def test_returns_latest_rejection_reason(self):
        base = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        self.seed_rejection(self.pkg.id, "First reason", created_at=base)
        self.seed_rejection(
            self.pkg.id, "Latest reason", created_at=base + timedelta(days=2)
        )
        info = self.moderation(self.pkg.id, self.owner)
        self.assertEqual(info.package_id, self.pkg.id)
        self.assertEqual(info.status, "rejected")
        self.assertEqual(info.rejection_reason, "Latest reason")
        # SQLite stores naive datetimes, so compare on the naive wall-clock value.
        self.assertEqual(
            info.rejected_at.replace(tzinfo=None),
            (base + timedelta(days=2)).replace(tzinfo=None),
        )

    def test_latest_rejection_is_deterministic_when_timestamps_match(self):
        same = datetime.datetime(2026, 2, 1, tzinfo=datetime.timezone.utc)
        self.seed_rejection(self.pkg.id, "Older id", created_at=same)
        self.seed_rejection(self.pkg.id, "Higher id", created_at=same)
        info = self.moderation(self.pkg.id, self.owner)
        self.assertEqual(info.rejection_reason, "Higher id")

    def test_no_rejection_returns_empty_moderation(self):
        pkg = self.seed_package(self.agency.id, title="Never rejected", status="active")
        info = self.moderation(pkg.id, self.owner)
        self.assertIsNone(info.rejection_reason)
        self.assertIsNone(info.rejected_at)

    def test_non_rejection_logs_are_ignored(self):
        self.db.add(
            models.PackageStatusLog(
                package_id=self.pkg.id,
                old_status="draft",
                new_status="pending",
                reason="submitted",
            )
        )
        self.db.commit()
        info = self.moderation(self.pkg.id, self.owner)
        self.assertIsNone(info.rejection_reason)

    def test_owner_can_read_moderation(self):
        self.seed_rejection(self.pkg.id, "Owner visible")
        info = self.moderation(self.pkg.id, self.owner)
        self.assertEqual(info.rejection_reason, "Owner visible")

    def test_admin_can_read_moderation(self):
        self.seed_rejection(self.pkg.id, "Admin visible")
        info = self.moderation(self.pkg.id, self.admin_user())
        self.assertEqual(info.rejection_reason, "Admin visible")

    def test_cross_agency_cannot_read_moderation(self):
        self.seed_rejection(self.pkg.id, "Secret")
        self.assert_http(
            403,
            "Not allowed",
            lambda: self.moderation(self.pkg.id, self.intruder),
        )

    def test_non_agency_cannot_read_moderation(self):
        self.assert_http(
            403,
            "Agency access required",
            lambda: self.moderation(self.pkg.id, self.customer_user()),
        )

    def test_missing_package_is_not_found(self):
        self.assert_http(
            404,
            "Package not found",
            lambda: self.moderation(999999, self.owner),
        )


class RejectionReasonPrivacyTests(AvailabilityBase):
    def test_public_package_schema_has_no_rejection_reason(self):
        self.assertNotIn("rejection_reason", schemas.Package.model_fields)
        self.assertNotIn("rejection_reason", schemas.PackageBase.model_fields)

    def test_moderation_schema_exposes_the_reason_only_to_its_own_endpoint(self):
        self.assertIn("rejection_reason", schemas.PackageModerationInfo.model_fields)

    def test_public_package_payload_never_carries_a_reason(self):
        agency = self.seed_agency("Owner")
        pkg = self.seed_package(agency.id, status="rejected")
        self.seed_rejection(pkg.id, "Do not leak this")
        payload = schemas.Package.model_validate(pkg).model_dump()
        self.assertNotIn("rejection_reason", payload)


if __name__ == "__main__":
    unittest.main()
