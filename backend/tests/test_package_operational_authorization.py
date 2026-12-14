"""Step 6B authorization tests for the packages router agency operations.

The agency package-management endpoints now resolve the caller's *acting* agency
through a local helper (``packages._resolve_acting_agency``) that delegates the
agency branch to the shared ``require_approved_agency`` dependency:

  * an ``active`` agency may create / read / update / duplicate / status-change /
    delete its **own** packages;
  * ``pending`` / ``rejected`` / ``suspended`` / ``deleted`` agencies are denied;
  * an agency can never touch another agency's packages, and a client-supplied
    ``agency_id`` cannot override the authenticated relationship;
  * admins keep unrestricted package management (resolver returns ``None``);
  * public package browsing and detail remain anonymous.

A real in-memory SQLite database is used (no hosted/production connection) and
the router handlers are invoked directly in-process.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, deps, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import packages  # noqa: E402

PASSWORD = "StrongPass1"

NON_ACTIVE_STATUSES = (
    models.AgencyStatus.PENDING.value,
    models.AgencyStatus.REJECTED.value,
    models.AgencyStatus.SUSPENDED.value,
    models.AgencyStatus.DELETED.value,
)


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


class PackageAuthorizationBase(unittest.TestCase):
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

    def seed_package(self, agency_id, title="Package", status="active", price=100.0):
        pkg = models.Package(
            title=title,
            description="d",
            price=price,
            status=status,
            destination="Baku",
            duration_days=3,
            capacity=2,
            agency_id=agency_id,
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
        return self.seed_user(f"agency-{agency_id}@example.com", models.UserRole.AGENCY, agency_id=agency_id)

    # -- request bodies ---------------------------------------------------
    def create_body(self, agency_id, title="New Package", **overrides):
        data = dict(
            title=title,
            description="d",
            price=100.0,
            destination="Baku",
            duration_days=3,
            capacity=2,
            agency_id=agency_id,
        )
        data.update(overrides)
        return schemas.PackageCreate(**data)

    # -- invocations ------------------------------------------------------
    def isolate(self, fn):
        """Run ``fn`` against a session that carries no dirty ORM state.

        ``format_package`` rewrites the stored ``images`` / ``highlights`` JSON
        *strings* into Python *lists* on the ORM instances it serialises. Those
        instances would otherwise be flushed back as lists on the next
        autoflush/commit, which SQLite rejects. Dropping the instances before and
        after each direct, in-process handler call keeps every operation isolated
        — the same ``expunge_all`` convention used by the package eager-loading
        tests. It touches only the test session; no production behaviour changes.
        """
        self.db.expunge_all()
        try:
            return fn()
        finally:
            self.db.expunge_all()

    def list_agency_me(self, user):
        return self.isolate(lambda: packages.list_my_agency_packages(
            user=user, db=self.db, skip=0, limit=100, status_filter=None, sortBy="date", sortOrder="desc"
        ))

    def package_targeted_ops(self, user, package_id, *, agency_id=1):
        """The operations that act on one specific package."""
        return [
            ("status", lambda: self.isolate(lambda: packages.update_package_status(
                package_id, schemas.PackageStatusUpdateRequest(status="draft"), user=user, db=self.db))),
            ("duplicate", lambda: self.isolate(lambda: packages.duplicate_package(
                package_id, schemas.PackageDuplicateRequest(), user=user, db=self.db))),
            ("update", lambda: self.isolate(lambda: packages.update_package(
                package_id, self.create_body(agency_id, title="edit"), user=user, db=self.db))),
            ("delete", lambda: self.isolate(lambda: packages.delete_package(package_id, user=user, db=self.db))),
        ]

    def assert_denied(self, checks, detail):
        for label, fn in checks:
            with self.assertRaises(HTTPException, msg=label) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, 403, label)
            self.assertEqual(ctx.exception.detail, detail, label)


class ActiveAgencyManagementTests(PackageAuthorizationBase):
    def test_active_owner_can_manage_own_packages(self):
        agency = self.seed_agency("Active")
        owner = self.agency_user(agency.id)
        pkg = self.seed_package(agency.id, title="Mine")

        # read
        listed = self.list_agency_me(owner)
        self.assertEqual([p.title for p in listed], ["Mine"])

        # create (client-supplied agency_id is overridden to the caller's agency)
        created = self.isolate(lambda: packages.create_package(
            self.create_body(999999, title="Created"), user=owner, db=self.db))
        self.assertEqual(created.agency_id, agency.id)

        # update
        updated = self.isolate(lambda: packages.update_package(
            pkg.id, self.create_body(999999, title="Renamed"), user=owner, db=self.db))
        self.assertEqual(updated.title, "Renamed")
        self.assertEqual(updated.agency_id, agency.id)

        # status change
        patched = self.isolate(lambda: packages.update_package_status(
            pkg.id, schemas.PackageStatusUpdateRequest(status="draft"), user=owner, db=self.db))
        self.assertEqual(patched.status, "draft")

        # duplicate
        copied = self.isolate(lambda: packages.duplicate_package(
            pkg.id, schemas.PackageDuplicateRequest(), user=owner, db=self.db))
        self.assertEqual(copied.agency_id, agency.id)

        # delete -> the status change above recorded a status-log entry, so the
        # package anchors history and is archived rather than physically removed.
        result = self.isolate(lambda: packages.delete_package(pkg.id, user=owner, db=self.db))
        self.assertEqual(result, {"message": "Package archived successfully", "archived": True})
        retained = self.db.query(models.Package).filter(models.Package.id == pkg.id).first()
        self.assertIsNotNone(retained)
        self.assertEqual(retained.status, "archived")

    def test_active_owner_create_ignores_client_supplied_agency_id(self):
        agency = self.seed_agency("Active")
        other = self.seed_agency("Other")
        owner = self.agency_user(agency.id)

        created = self.isolate(lambda: packages.create_package(
            self.create_body(other.id, title="Sneaky"), user=owner, db=self.db))

        self.assertEqual(created.agency_id, agency.id)
        self.assertNotEqual(created.agency_id, other.id)

    def test_active_owner_update_cannot_reassign_agency(self):
        agency = self.seed_agency("Active")
        other = self.seed_agency("Other")
        owner = self.agency_user(agency.id)
        pkg = self.seed_package(agency.id, title="Mine")

        updated = self.isolate(lambda: packages.update_package(
            pkg.id, self.create_body(other.id, title="Mine2"), user=owner, db=self.db))

        self.assertEqual(updated.agency_id, agency.id)


class NonActiveAgencyDeniedTests(PackageAuthorizationBase):
    def test_non_active_agencies_are_denied_all_operational_actions(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                agency = self.seed_agency("Inactive", status_value)
                owner = self.agency_user(agency.id)
                pkg = self.seed_package(agency.id, title="P")

                checks = self.package_targeted_ops(owner, pkg.id, agency_id=agency.id)
                checks.append(("list_agency_me", lambda: self.list_agency_me(owner)))
                checks.append(("create", lambda: self.isolate(lambda: packages.create_package(
                    self.create_body(agency.id, title="New"), user=owner, db=self.db))))
                self.assert_denied(checks, "Agency is not active")


class OwnershipIsolationTests(PackageAuthorizationBase):
    def test_agency_cannot_touch_another_agencys_packages(self):
        a = self.seed_agency("A")
        b = self.seed_agency("B")
        owner_a = self.agency_user(a.id)
        pkg_b = self.seed_package(b.id, title="B only")

        self.assert_denied(self.package_targeted_ops(owner_a, pkg_b.id, agency_id=b.id), "Not allowed")

    def test_agency_listing_is_scoped_to_own_agency(self):
        a = self.seed_agency("A")
        b = self.seed_agency("B")
        owner_a = self.agency_user(a.id)
        self.seed_package(a.id, title="A1")
        self.seed_package(b.id, title="B1")

        titles = sorted(p.title for p in self.list_agency_me(owner_a))

        self.assertEqual(titles, ["A1"])

    def test_agency_without_link_is_denied(self):
        b = self.seed_agency("B")
        pkg_b = self.seed_package(b.id, title="B only")
        orphan = self.seed_user("orphan@example.com", models.UserRole.AGENCY)

        self.assert_denied(self.package_targeted_ops(orphan, pkg_b.id), "Agency access required")

    def test_customer_is_denied_all_operational_actions(self):
        a = self.seed_agency("A")
        customer = self.customer_user()
        pkg = self.seed_package(a.id, title="A1")

        checks = self.package_targeted_ops(customer, pkg.id)
        checks.append(("list_agency_me", lambda: self.list_agency_me(customer)))
        checks.append(("create", lambda: self.isolate(lambda: packages.create_package(
            self.create_body(a.id, title="New"), user=customer, db=self.db))))
        self.assert_denied(checks, "Agency access required")


class AdminAccessPreservedTests(PackageAuthorizationBase):
    def test_admin_can_manage_any_package(self):
        agency = self.seed_agency("A", models.AgencyStatus.PENDING.value)
        admin = self.admin_user()
        pkg = self.seed_package(agency.id, title="P")

        self.assertEqual([p.title for p in self.list_agency_me(admin)], ["P"])

        created = self.isolate(lambda: packages.create_package(
            self.create_body(agency.id, title="Admin New"), user=admin, db=self.db))
        self.assertEqual(created.agency_id, agency.id)

        patched = self.isolate(lambda: packages.update_package_status(
            pkg.id, schemas.PackageStatusUpdateRequest(status="draft"), user=admin, db=self.db))
        self.assertEqual(patched.status, "draft")

        duplicated = self.isolate(lambda: packages.duplicate_package(
            pkg.id, schemas.PackageDuplicateRequest(), user=admin, db=self.db))
        self.assertNotEqual(duplicated.id, pkg.id)

        # delete -> the status change above recorded a status-log entry, so the
        # package anchors history and is archived rather than physically removed.
        deleted = self.isolate(lambda: packages.delete_package(pkg.id, user=admin, db=self.db))
        self.assertEqual(deleted, {"message": "Package archived successfully", "archived": True})

    def test_admin_create_uses_explicit_agency_id(self):
        admin = self.admin_user()
        # The schema requires ``agency_id``; an admin supplies it explicitly and the
        # endpoint keeps it (no acting-agency override applies to admins).
        body = self.create_body(1, title="New")
        created = self.isolate(lambda: packages.create_package(body, user=admin, db=self.db))
        self.assertEqual(created.agency_id, 1)


class PublicBrowsingTests(PackageAuthorizationBase):
    def test_public_routes_have_no_required_auth_dependency(self):
        for path, method in (("/", "GET"), ("/search", "GET"), ("/{package_id}", "GET"), ("/{package_id}/reviews", "GET")):
            with self.subTest(path=path, method=method):
                route = find_route(path, method)
                self.assertNotIn(deps.get_current_user, dependency_calls(route.dependant))

    def test_get_packages_is_public_and_unchanged(self):
        agency = self.seed_agency("A")
        self.seed_package(agency.id, title="Visible", status="active")
        self.seed_package(agency.id, title="Hidden", status="draft")

        items = self.isolate(lambda: packages.get_packages(skip=0, limit=100, db=self.db))

        self.assertEqual([p.title for p in items], ["Visible"])

    def test_get_package_detail_is_public(self):
        agency = self.seed_agency("A")
        pkg = self.seed_package(agency.id, title="Visible", status="active")

        found = self.isolate(lambda: packages.get_package(pkg.id, user=None, db=self.db))

        self.assertEqual(found.id, pkg.id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
