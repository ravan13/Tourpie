"""Sprint 3.1 tests: package status lifecycle and admin moderation.

Covers the six canonical package statuses (``draft`` / ``pending`` / ``active`` /
``rejected`` / ``archived`` / ``expired``), the agency submission workflow, the
admin approval/rejection endpoints, transition validation, ownership isolation,
public visibility after approval and the ``package_status_logs`` audit trail.

A real in-memory SQLite database is used (no hosted/production connection) and
the router handlers are invoked directly in-process, following the conventions
of ``test_package_operational_authorization.py``.
"""

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, deps, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import packages  # noqa: E402

PASSWORD = "StrongPass1"

CANONICAL_STATUSES = ("draft", "pending", "active", "rejected", "archived", "expired")


def find_route(path, method):
    for route in packages.router.routes:
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set()):
            return route
    raise AssertionError(f"route {method} {path} not found")


def dependency_calls(dependant):
    calls = []
    for dep in dependant.dependencies:
        calls.append(dep.call)
        calls.extend(dependency_calls(dep))
    return calls


class ModerationBase(unittest.TestCase):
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

    # -- invocation helper ------------------------------------------------
    def isolate(self, fn):
        """Run ``fn`` against a session with no dirty ORM state.

        ``format_package`` rewrites the stored ``images`` / ``highlights`` JSON
        strings into Python lists on the instances it serialises; dropping the
        instances before and after each direct handler call keeps every
        operation isolated (same convention as the package authorization tests).
        """
        self.db.expunge_all()
        try:
            return fn()
        finally:
            self.db.expunge_all()

    # -- assertions helpers -----------------------------------------------
    def assert_http(self, status_code, detail, fn):
        with self.assertRaises(HTTPException) as ctx:
            fn()
        self.assertEqual(ctx.exception.status_code, status_code)
        if detail is not None:
            self.assertEqual(ctx.exception.detail, detail)
        return ctx.exception

    def status_logs(self, package_id):
        return (
            self.db.query(models.PackageStatusLog)
            .filter(models.PackageStatusLog.package_id == package_id)
            .order_by(models.PackageStatusLog.id.asc())
            .all()
        )

    def stored_status(self, package_id):
        pkg = self.db.query(models.Package).filter(models.Package.id == package_id).first()
        return pkg.status if pkg is not None else None


class CanonicalStatusTests(ModerationBase):
    def test_package_status_set_and_restricted_set(self):
        self.assertEqual(packages.PACKAGE_STATUSES, set(CANONICAL_STATUSES))
        self.assertEqual(
            packages.AGENCY_RESTRICTED_STATUSES, {"pending", "active", "rejected", "expired"}
        )

    def test_schema_accepts_every_canonical_status(self):
        for value in CANONICAL_STATUSES:
            with self.subTest(status=value):
                body = schemas.PackageStatusUpdateRequest(status=value)
                self.assertEqual(body.status, value)

    def test_transition_matrix_covers_every_status(self):
        for value in CANONICAL_STATUSES:
            with self.subTest(status=value):
                self.assertIn(value, packages._ALLOWED_STATUS_TRANSITIONS)

    def test_normalize_status_rejects_unknown_and_never_returns_active(self):
        for value in ("bogus", "", "   ", None, "actve"):
            with self.subTest(value=value):
                with self.assertRaises(packages.InvalidPackageStatus):
                    packages._normalize_status(value)
        # A valid value is canonicalized rather than replaced.
        self.assertEqual(packages._normalize_status("  DRAFT "), "draft")
        self.assertEqual(packages._normalize_status("Pending"), "pending")

    def test_stored_status_is_fail_closed(self):
        class Row:
            def __init__(self, value):
                self.status = value

        self.assertEqual(packages._stored_status(Row("Active")), "active")
        for value in ("legacy", "", None, 123):
            with self.subTest(value=value):
                self.assertIsNone(packages._stored_status(Row(value)))


class AgencySubmissionTests(ModerationBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Active")
        self.owner = self.agency_user(self.agency.id)

    def test_agency_submits_draft_for_review(self):
        pkg = self.seed_package(self.agency.id, status="draft")

        result = self.isolate(
            lambda: packages.submit_package_for_review(pkg.id, user=self.owner, db=self.db)
        )

        self.assertEqual(result.status, "pending")
        self.assertEqual(self.stored_status(pkg.id), "pending")
        log = self.status_logs(pkg.id)[-1]
        self.assertEqual((log.old_status, log.new_status, log.reason), ("draft", "pending", "submitted"))
        self.assertEqual(log.changed_by_user_id, self.owner.id)
        self.assertIsNotNone(log.created_at)

    def test_rejected_package_can_be_resubmitted(self):
        pkg = self.seed_package(self.agency.id, status="rejected")

        result = self.isolate(
            lambda: packages.submit_package_for_review(pkg.id, user=self.owner, db=self.db)
        )

        self.assertEqual(result.status, "pending")

    def test_active_package_cannot_be_submitted(self):
        pkg = self.seed_package(self.agency.id, status="active")

        self.assert_http(
            400,
            "Only draft or rejected packages can be submitted for review",
            lambda: self.isolate(
                lambda: packages.submit_package_for_review(pkg.id, user=self.owner, db=self.db)
            ),
        )

    def test_pending_package_cannot_be_submitted_twice(self):
        pkg = self.seed_package(self.agency.id, status="pending")

        self.assert_http(
            400,
            "Only draft or rejected packages can be submitted for review",
            lambda: self.isolate(
                lambda: packages.submit_package_for_review(pkg.id, user=self.owner, db=self.db)
            ),
        )

    def test_archived_package_cannot_be_submitted(self):
        pkg = self.seed_package(self.agency.id, status="archived")

        self.assert_http(
            400,
            "Only draft or rejected packages can be submitted for review",
            lambda: self.isolate(
                lambda: packages.submit_package_for_review(pkg.id, user=self.owner, db=self.db)
            ),
        )

    def test_non_active_agency_cannot_submit(self):
        agency = self.seed_agency("Suspended", models.AgencyStatus.SUSPENDED.value)
        owner = self.agency_user(agency.id)
        pkg = self.seed_package(agency.id, status="draft")

        self.assert_http(
            403,
            "Agency is not active",
            lambda: self.isolate(
                lambda: packages.submit_package_for_review(pkg.id, user=owner, db=self.db)
            ),
        )

    def test_customer_cannot_submit(self):
        customer = self.customer_user()
        pkg = self.seed_package(self.agency.id, status="draft")

        self.assert_http(
            403,
            "Agency access required",
            lambda: self.isolate(
                lambda: packages.submit_package_for_review(pkg.id, user=customer, db=self.db)
            ),
        )

    def test_unknown_package_submit_is_404(self):
        self.assert_http(
            404,
            "Package not found",
            lambda: self.isolate(
                lambda: packages.submit_package_for_review(999999, user=self.owner, db=self.db)
            ),
        )


class AgencyCannotSelfPublishTests(ModerationBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Active")
        self.owner = self.agency_user(self.agency.id)

    def test_agency_direct_activation_is_forbidden(self):
        pkg = self.seed_package(self.agency.id, status="draft")

        self.assert_http(
            403,
            "Admin approval required",
            lambda: self.isolate(
                lambda: packages.update_package_status(
                    pkg.id, schemas.PackageStatusUpdateRequest(status="active"), user=self.owner, db=self.db
                )
            ),
        )
        self.assertEqual(self.stored_status(pkg.id), "draft")

    def test_agency_cannot_reject_own_package(self):
        pkg = self.seed_package(self.agency.id, status="pending")

        self.assert_http(
            403,
            "Admin approval required",
            lambda: self.isolate(
                lambda: packages.update_package_status(
                    pkg.id,
                    schemas.PackageStatusUpdateRequest(status="rejected", reason="nope"),
                    user=self.owner,
                    db=self.db,
                )
            ),
        )

    def test_agency_cannot_queue_via_status_endpoint(self):
        pkg = self.seed_package(self.agency.id, status="draft")

        self.assert_http(
            403,
            "Admin approval required",
            lambda: self.isolate(
                lambda: packages.update_package_status(
                    pkg.id, schemas.PackageStatusUpdateRequest(status="pending"), user=self.owner, db=self.db
                )
            ),
        )

    def test_agency_cannot_expire_own_package(self):
        pkg = self.seed_package(self.agency.id, status="active")

        self.assert_http(
            403,
            "Admin approval required",
            lambda: self.isolate(
                lambda: packages.update_package_status(
                    pkg.id, schemas.PackageStatusUpdateRequest(status="expired"), user=self.owner, db=self.db
                )
            ),
        )

    def test_agency_create_forces_draft(self):
        body = schemas.PackageCreate(
            title="Sneaky publish",
            description="d",
            price=100.0,
            destination="Baku",
            duration_days=3,
            capacity=2,
            status="active",
            agency_id=self.agency.id,
        )

        created = self.isolate(
            lambda: packages.create_package(body, user=self.owner, db=self.db)
        )

        self.assertEqual(created.status, "draft")
        self.assertEqual(self.stored_status(created.id), "draft")

    def test_agency_duplicate_is_forced_to_draft(self):
        src = self.seed_package(self.agency.id, status="active")

        copied = self.isolate(
            lambda: packages.duplicate_package(
                src.id, schemas.PackageDuplicateRequest(status="active"), user=self.owner, db=self.db
            )
        )

        self.assertEqual(copied.status, "draft")

    def test_agency_may_unpublish_active_package_to_draft(self):
        pkg = self.seed_package(self.agency.id, status="active")

        patched = self.isolate(
            lambda: packages.update_package_status(
                pkg.id, schemas.PackageStatusUpdateRequest(status="draft"), user=self.owner, db=self.db
            )
        )

        self.assertEqual(patched.status, "draft")

    def test_agency_may_archive_own_draft(self):
        pkg = self.seed_package(self.agency.id, status="draft")

        patched = self.isolate(
            lambda: packages.update_package_status(
                pkg.id,
                schemas.PackageStatusUpdateRequest(status="archived", reason="archive"),
                user=self.owner,
                db=self.db,
            )
        )

        self.assertEqual(patched.status, "archived")

    def test_agency_may_restore_archived_to_draft(self):
        pkg = self.seed_package(self.agency.id, status="archived")

        patched = self.isolate(
            lambda: packages.update_package_status(
                pkg.id, schemas.PackageStatusUpdateRequest(status="draft"), user=self.owner, db=self.db
            )
        )

        self.assertEqual(patched.status, "draft")


class InvalidTransitionTests(ModerationBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Active")
        self.owner = self.agency_user(self.agency.id)
        self.admin = self.admin_user()

    def test_agency_cannot_archive_a_pending_submission(self):
        pkg = self.seed_package(self.agency.id, status="pending")

        self.assert_http(
            400,
            "Invalid status transition: pending -> archived",
            lambda: self.isolate(
                lambda: packages.update_package_status(
                    pkg.id,
                    schemas.PackageStatusUpdateRequest(status="archived"),
                    user=self.owner,
                    db=self.db,
                )
            ),
        )

    def test_agency_cannot_archive_a_rejected_package(self):
        pkg = self.seed_package(self.agency.id, status="rejected")

        self.assert_http(
            400,
            "Invalid status transition: rejected -> archived",
            lambda: self.isolate(
                lambda: packages.update_package_status(
                    pkg.id,
                    schemas.PackageStatusUpdateRequest(status="archived"),
                    user=self.owner,
                    db=self.db,
                )
            ),
        )

    def test_ensure_status_transition_rejects_unknown_origin(self):
        with self.assertRaises(HTTPException) as ctx:
            packages._ensure_status_transition("legacy", "draft")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_agency_edit_cannot_publish_via_put(self):
        pkg = self.seed_package(self.agency.id, status="draft")
        body = schemas.PackageCreate(
            title="Edited",
            description="d",
            price=100.0,
            destination="Baku",
            duration_days=3,
            capacity=2,
            status="active",
            agency_id=self.agency.id,
        )

        self.assert_http(
            403,
            "Admin approval required",
            lambda: self.isolate(
                lambda: packages.update_package(pkg.id, body, user=self.owner, db=self.db)
            ),
        )
        self.assertEqual(self.stored_status(pkg.id), "draft")


class AdminModerationTests(ModerationBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Active")
        self.owner = self.agency_user(self.agency.id)
        self.admin = self.admin_user()

    def test_admin_lists_only_pending_packages(self):
        pending_a = self.seed_package(self.agency.id, title="Pending A", status="pending")
        self.seed_package(self.agency.id, title="Draft", status="draft")
        other = self.seed_agency("Other")
        pending_b = self.seed_package(other.id, title="Pending B", status="pending")

        queue = self.isolate(
            lambda: packages.list_pending_packages(skip=0, limit=100, user=self.admin, db=self.db)
        )

        self.assertEqual(sorted(p.title for p in queue), ["Pending A", "Pending B"])
        self.assertEqual({p.id for p in queue}, {pending_a.id, pending_b.id})

    def test_pending_route_registered_before_dynamic_detail_route(self):
        paths = [getattr(route, "path", None) for route in packages.router.routes]
        self.assertIn("/pending", paths)
        self.assertLess(paths.index("/pending"), paths.index("/{package_id}"))

    def test_admin_approves_pending_package(self):
        pkg = self.seed_package(self.agency.id, status="pending")

        result = self.isolate(
            lambda: packages.approve_package(pkg.id, user=self.admin, db=self.db)
        )

        self.assertEqual(result.status, "active")
        self.assertEqual(self.stored_status(pkg.id), "active")
        log = self.status_logs(pkg.id)[-1]
        self.assertEqual((log.old_status, log.new_status, log.reason), ("pending", "active", "approved"))
        self.assertEqual(log.changed_by_user_id, self.admin.id)

    def test_admin_rejects_pending_package_with_reason(self):
        pkg = self.seed_package(self.agency.id, status="pending")

        result = self.isolate(
            lambda: packages.reject_package(
                pkg.id, schemas.PackageRejectRequest(reason="  Missing itinerary  "), user=self.admin, db=self.db
            )
        )

        self.assertEqual(result.status, "rejected")
        self.assertEqual(self.stored_status(pkg.id), "rejected")
        log = self.status_logs(pkg.id)[-1]
        self.assertEqual(log.old_status, "pending")
        self.assertEqual(log.new_status, "rejected")
        self.assertEqual(log.reason, "Missing itinerary")
        self.assertEqual(log.changed_by_user_id, self.admin.id)

    def test_approve_requires_pending_status(self):
        for status_value in ("draft", "active", "rejected", "archived"):
            with self.subTest(status=status_value):
                pkg = self.seed_package(self.agency.id, status=status_value)
                self.assert_http(
                    400,
                    "Only pending packages can be approved",
                    lambda: self.isolate(
                        lambda: packages.approve_package(pkg.id, user=self.admin, db=self.db)
                    ),
                )

    def test_reject_requires_pending_status(self):
        pkg = self.seed_package(self.agency.id, status="draft")

        self.assert_http(
            400,
            "Only pending packages can be rejected",
            lambda: self.isolate(
                lambda: packages.reject_package(
                    pkg.id, schemas.PackageRejectRequest(reason="no"), user=self.admin, db=self.db
                )
            ),
        )

    def test_approve_rejects_package_whose_window_has_ended(self):
        # Anchored to the handler's own UTC clock so the assertion cannot flip
        # across the local-timezone / UTC date boundary.
        past = packages._today_utc() - timedelta(days=1)
        pkg = self.seed_package(self.agency.id, status="pending", end_date=past)

        with mock.patch.object(packages, "_apply_lifecycle_updates", lambda db: None):
            exc = self.assert_http(
                400,
                None,
                lambda: self.isolate(
                    lambda: packages.approve_package(pkg.id, user=self.admin, db=self.db)
                ),
            )
        self.assertIn("expired", exc.detail)

    def test_approve_and_reject_unknown_package_is_404(self):
        self.assert_http(
            404,
            "Package not found",
            lambda: self.isolate(
                lambda: packages.approve_package(999999, user=self.admin, db=self.db)
            ),
        )


class RejectionReasonTests(unittest.TestCase):
    def test_reason_is_required(self):
        with self.assertRaises(ValidationError):
            schemas.PackageRejectRequest()

    def test_blank_reason_is_rejected(self):
        for value in ("", "   ", "\t\n"):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    schemas.PackageRejectRequest(reason=value)

    def test_reason_is_trimmed(self):
        self.assertEqual(schemas.PackageRejectRequest(reason="  fix photos ").reason, "fix photos")

    def test_overlong_reason_is_rejected(self):
        with self.assertRaises(ValidationError):
            schemas.PackageRejectRequest(reason="x" * (schemas.PACKAGE_REJECTION_REASON_MAX_LENGTH + 1))


class UnauthorizedModerationTests(ModerationBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Active")
        self.owner = self.agency_user(self.agency.id)
        self.customer = self.customer_user()
        self.pkg = self.seed_package(self.agency.id, status="pending")

    def test_agency_cannot_list_pending_queue(self):
        self.assert_http(
            403,
            "Admin access required",
            lambda: self.isolate(
                lambda: packages.list_pending_packages(skip=0, limit=100, user=self.owner, db=self.db)
            ),
        )

    def test_customer_cannot_list_pending_queue(self):
        self.assert_http(
            403,
            "Admin access required",
            lambda: self.isolate(
                lambda: packages.list_pending_packages(skip=0, limit=100, user=self.customer, db=self.db)
            ),
        )

    def test_agency_cannot_approve(self):
        self.assert_http(
            403,
            "Admin access required",
            lambda: self.isolate(
                lambda: packages.approve_package(self.pkg.id, user=self.owner, db=self.db)
            ),
        )
        self.assertEqual(self.stored_status(self.pkg.id), "pending")

    def test_agency_cannot_reject(self):
        self.assert_http(
            403,
            "Admin access required",
            lambda: self.isolate(
                lambda: packages.reject_package(
                    self.pkg.id, schemas.PackageRejectRequest(reason="no"), user=self.owner, db=self.db
                )
            ),
        )

    def test_customer_cannot_approve_or_reject(self):
        self.assert_http(
            403,
            "Admin access required",
            lambda: self.isolate(
                lambda: packages.approve_package(self.pkg.id, user=self.customer, db=self.db)
            ),
        )
        self.assert_http(
            403,
            "Admin access required",
            lambda: self.isolate(
                lambda: packages.reject_package(
                    self.pkg.id, schemas.PackageRejectRequest(reason="no"), user=self.customer, db=self.db
                )
            ),
        )

    def test_moderation_routes_require_authentication(self):
        for path, method in (
            ("/pending", "GET"),
            ("/{package_id}/submit", "POST"),
            ("/{package_id}/approve", "POST"),
            ("/{package_id}/reject", "POST"),
        ):
            with self.subTest(path=path, method=method):
                route = find_route(path, method)
                self.assertIn(deps.get_current_user, dependency_calls(route.dependant))


class OwnershipIsolationTests(ModerationBase):
    def setUp(self):
        super().setUp()
        self.a = self.seed_agency("A")
        self.b = self.seed_agency("B")
        self.owner_a = self.agency_user(self.a.id)

    def test_agency_cannot_submit_another_agencys_package(self):
        pkg_b = self.seed_package(self.b.id, status="draft")

        self.assert_http(
            403,
            "Not allowed",
            lambda: self.isolate(
                lambda: packages.submit_package_for_review(pkg_b.id, user=self.owner_a, db=self.db)
            ),
        )

    def test_agency_without_link_cannot_submit(self):
        pkg = self.seed_package(self.a.id, status="draft")
        orphan = self.seed_user("orphan@example.com", models.UserRole.AGENCY)

        self.assert_http(
            403,
            "Agency access required",
            lambda: self.isolate(
                lambda: packages.submit_package_for_review(pkg.id, user=orphan, db=self.db)
            ),
        )

    def test_admin_may_submit_on_behalf_of_any_agency(self):
        admin = self.admin_user()
        pkg = self.seed_package(self.b.id, status="draft")

        result = self.isolate(
            lambda: packages.submit_package_for_review(pkg.id, user=admin, db=self.db)
        )

        self.assertEqual(result.status, "pending")


class PublicVisibilityAfterApprovalTests(ModerationBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Active")
        self.owner = self.agency_user(self.agency.id)
        self.admin = self.admin_user()

    def public_titles(self):
        items = self.isolate(lambda: packages.get_packages(skip=0, limit=100, db=self.db))
        return {p.title for p in items}

    def test_pending_and_draft_packages_are_not_public(self):
        self.seed_package(self.agency.id, title="D", status="draft")
        self.seed_package(self.agency.id, title="P", status="pending")

        self.assertEqual(self.public_titles(), set())

    def test_package_becomes_public_only_after_admin_approval(self):
        pkg = self.seed_package(self.agency.id, title="Review me", status="draft")

        self.isolate(lambda: packages.submit_package_for_review(pkg.id, user=self.owner, db=self.db))
        self.assertEqual(self.public_titles(), set())
        self.assert_http(
            404,
            "Package not found",
            lambda: self.isolate(lambda: packages.get_package(pkg.id, user=None, db=self.db)),
        )

        self.isolate(lambda: packages.approve_package(pkg.id, user=self.admin, db=self.db))

        self.assertEqual(self.public_titles(), {"Review me"})
        found = self.isolate(lambda: packages.get_package(pkg.id, user=None, db=self.db))
        self.assertEqual(found.id, pkg.id)

    def test_rejected_package_is_not_public(self):
        pkg = self.seed_package(self.agency.id, title="Rejected", status="pending")

        self.isolate(
            lambda: packages.reject_package(
                pkg.id, schemas.PackageRejectRequest(reason="no"), user=self.admin, db=self.db
            )
        )

        self.assertEqual(self.public_titles(), set())

    def test_active_package_of_non_active_agency_is_not_public(self):
        suspended = self.seed_agency("Suspended", models.AgencyStatus.SUSPENDED.value)
        self.seed_package(suspended.id, title="Hidden", status="active")

        self.assertEqual(self.public_titles(), set())

    def test_agency_still_sees_its_own_pending_package(self):
        pkg = self.seed_package(self.agency.id, title="Mine", status="pending")

        listed = self.isolate(
            lambda: packages.list_my_agency_packages(
                user=self.owner, db=self.db, skip=0, limit=100, status_filter=None,
                sortBy="date", sortOrder="desc",
            )
        )

        self.assertEqual({p.id for p in listed}, {pkg.id})


class AuditHistoryTests(ModerationBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Active")
        self.owner = self.agency_user(self.agency.id)
        self.admin = self.admin_user()

    def test_full_lifecycle_is_recorded_in_order(self):
        body = schemas.PackageCreate(
            title="Lifecycle",
            description="d",
            price=100.0,
            destination="Baku",
            duration_days=3,
            capacity=2,
            status="draft",
            agency_id=self.agency.id,
        )
        created = self.isolate(lambda: packages.create_package(body, user=self.owner, db=self.db))
        self.isolate(
            lambda: packages.submit_package_for_review(created.id, user=self.owner, db=self.db)
        )
        self.isolate(lambda: packages.approve_package(created.id, user=self.admin, db=self.db))

        logs = self.status_logs(created.id)

        self.assertEqual(
            [(log.old_status, log.new_status, log.reason) for log in logs],
            [
                (None, "draft", "created"),
                ("draft", "pending", "submitted"),
                ("pending", "active", "approved"),
            ],
        )
        self.assertEqual([log.changed_by_user_id for log in logs], [self.owner.id, self.owner.id, self.admin.id])
        for log in logs:
            self.assertIsNotNone(log.created_at)
            self.assertEqual(log.package_id, created.id)

    def test_rejection_reason_is_stored_in_audit_history(self):
        pkg = self.seed_package(self.agency.id, status="pending")

        self.isolate(
            lambda: packages.reject_package(
                pkg.id, schemas.PackageRejectRequest(reason="Photos too low resolution"),
                user=self.admin, db=self.db,
            )
        )

        log = self.status_logs(pkg.id)[-1]
        self.assertEqual(log.reason, "Photos too low resolution")
        self.assertEqual(log.new_status, "rejected")
        self.assertEqual(log.changed_by_user_id, self.admin.id)

    def test_history_blocks_hard_delete_and_archives_instead(self):
        pkg = self.seed_package(self.agency.id, status="draft")
        self.isolate(lambda: packages.submit_package_for_review(pkg.id, user=self.owner, db=self.db))
        self.isolate(
            lambda: packages.reject_package(
                pkg.id, schemas.PackageRejectRequest(reason="no"), user=self.admin, db=self.db
            )
        )

        result = self.isolate(lambda: packages.delete_package(pkg.id, user=self.admin, db=self.db))

        self.assertEqual(result, {"message": "Package archived successfully", "archived": True})
        self.assertEqual(self.stored_status(pkg.id), "archived")

    def test_invalid_status_filter_is_rejected(self):
        self.assert_http(
            400,
            "Invalid status filter",
            lambda: self.isolate(
                lambda: packages.list_my_agency_packages(
                    user=self.owner, db=self.db, skip=0, limit=100, status_filter="bogus",
                    sortBy="date", sortOrder="desc",
                )
            ),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
