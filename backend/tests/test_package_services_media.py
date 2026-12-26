"""Sprint 3.3.2 tests: package included/excluded services and safe image references.

Covers:
  * the ``included_services`` / ``excluded_services`` request+response fields (structured
    ``List[str]`` coercion, ordering, create/update round-trip, duplicate copy);
  * legacy ``NULL`` service columns serialising to empty lists;
  * the per-item / per-list validation caps;
  * the package image URL guard: ``data:`` / ``javascript:`` / other unsafe schemes are
    rejected, managed relative keys and http(s) URLs are accepted, and one agency cannot
    attach another agency's uploaded package image.

A real in-memory SQLite database is used (no hosted/production connection) and the router
handlers are invoked directly in-process, following the conventions of
``test_package_moderation_workflow.py``.
"""

import json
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
from app.routers import packages  # noqa: E402

PASSWORD = "StrongPass1"


class PackageMediaBase(unittest.TestCase):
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

    def agency_user(self, agency_id):
        return self.seed_user(
            f"agency-{agency_id}@example.com", models.UserRole.AGENCY, agency_id=agency_id
        )

    def admin_user(self):
        return self.seed_user("admin@example.com", models.UserRole.ADMIN)

    # -- helpers ----------------------------------------------------------
    def create_body(self, agency_id, title="New Package", **overrides):
        data = dict(
            title=title,
            description="d",
            price=100.0,
            status="draft",
            destination="Baku",
            duration_days=3,
            capacity=2,
            agency_id=agency_id,
        )
        data.update(overrides)
        return schemas.PackageCreate(**data)

    def isolate(self, fn):
        """Run ``fn`` with no dirty ORM state (``format_package`` mutates text columns)."""
        self.db.expunge_all()
        try:
            return fn()
        finally:
            self.db.expunge_all()

    def raw_row(self, package_id):
        """Load a package row fresh from the database, bypassing any mutated instance."""
        self.db.expunge_all()
        return self.db.query(models.Package).filter(models.Package.id == package_id).first()

    def assert_http(self, status_code, fn):
        with self.assertRaises(HTTPException) as ctx:
            fn()
        self.assertEqual(ctx.exception.status_code, status_code)
        return ctx.exception


class ServiceSchemaTests(PackageMediaBase):
    def test_schema_accepts_structured_lists(self):
        body = self.create_body(1, included_services=["Breakfast", "Guide"], excluded_services=["Flights"])
        self.assertEqual(body.included_services, ["Breakfast", "Guide"])
        self.assertEqual(body.excluded_services, ["Flights"])

    def test_schema_coerces_legacy_json_string(self):
        body = self.create_body(1, included_services='["Breakfast", "Guide"]')
        self.assertEqual(body.included_services, ["Breakfast", "Guide"])

    def test_schema_null_becomes_empty_list(self):
        body = self.create_body(1, included_services=None, excluded_services=None)
        self.assertEqual(body.included_services, [])
        self.assertEqual(body.excluded_services, [])

    def test_created_package_without_services_stores_empty_lists(self):
        agency = self.seed_agency("Active")
        owner = self.agency_user(agency.id)
        result = self.isolate(
            lambda: packages.create_package(self.create_body(agency.id), user=owner, db=self.db)
        )
        self.assertEqual(result.included_services, [])
        self.assertEqual(result.excluded_services, [])
        self.assertEqual(json.loads(self.raw_row(result.id).included_services), [])


class ServiceRoundTripTests(PackageMediaBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Active")
        self.owner = self.agency_user(self.agency.id)

    def test_create_round_trip_preserves_order(self):
        included = ["Breakfast", "Airport transfer", "Local guide"]
        excluded = ["Flights", "Insurance"]
        result = self.isolate(
            lambda: packages.create_package(
                self.create_body(self.agency.id, included_services=included, excluded_services=excluded),
                user=self.owner,
                db=self.db,
            )
        )
        self.assertEqual(result.included_services, included)
        self.assertEqual(result.excluded_services, excluded)

        # The persisted column is the JSON-serialised list, in order.
        stored = self.raw_row(result.id)
        self.assertEqual(json.loads(stored.included_services), included)
        self.assertEqual(json.loads(stored.excluded_services), excluded)

    def test_update_round_trip_preserves_order(self):
        pkg = self.seed_package(self.agency.id, included_services=json.dumps(["A"]))
        updated_included = ["A", "B", "C"]
        result = self.isolate(
            lambda: packages.update_package(
                pkg.id,
                self.create_body(self.agency.id, title="Edited", included_services=updated_included),
                user=self.owner,
                db=self.db,
            )
        )
        self.assertEqual(result.included_services, updated_included)
        self.assertEqual(result.excluded_services, [])
        self.assertEqual(json.loads(self.raw_row(pkg.id).included_services), updated_included)

    def test_legacy_null_columns_serialize_to_empty_lists(self):
        pkg = self.seed_package(self.agency.id)  # included/excluded services are NULL
        formatted = self.isolate(lambda: packages.format_package(self.raw_row(pkg.id)))
        self.assertEqual(formatted.included_services, [])
        self.assertEqual(formatted.excluded_services, [])

    def test_too_many_items_rejected(self):
        too_many = [f"item-{i}" for i in range(packages.PACKAGE_SERVICE_ITEMS_MAX + 1)]
        self.assert_http(
            400,
            lambda: self.isolate(
                lambda: packages.create_package(
                    self.create_body(self.agency.id, included_services=too_many),
                    user=self.owner,
                    db=self.db,
                )
            ),
        )

    def test_item_too_long_rejected(self):
        long_item = "x" * (packages.PACKAGE_SERVICE_ITEM_MAX_LENGTH + 1)
        self.assert_http(
            400,
            lambda: self.isolate(
                lambda: packages.create_package(
                    self.create_body(self.agency.id, excluded_services=[long_item]),
                    user=self.owner,
                    db=self.db,
                )
            ),
        )

    def test_duplicate_copies_services(self):
        pkg = self.seed_package(
            self.agency.id,
            included_services=json.dumps(["Breakfast", "Guide"]),
            excluded_services=json.dumps(["Flights"]),
        )
        copy = self.isolate(
            lambda: packages.duplicate_package(
                pkg.id, schemas.PackageDuplicateRequest(), user=self.owner, db=self.db
            )
        )
        self.assertEqual(copy.included_services, ["Breakfast", "Guide"])
        self.assertEqual(copy.excluded_services, ["Flights"])


class PackageImageUrlGuardTests(PackageMediaBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Active")
        self.owner = self.agency_user(self.agency.id)
        self._seq = self.agency.id  # keep subsequent agency ids distinct

    def _guard(self, value, agency=None):
        packages._validate_package_image_url(value, agency)

    def test_data_url_rejected(self):
        self.assert_http(400, lambda: self._guard("data:image/png;base64,AAAA", self.agency))

    def test_javascript_url_rejected(self):
        self.assert_http(400, lambda: self._guard("javascript:alert(1)", self.agency))

    def test_file_scheme_rejected(self):
        self.assert_http(400, lambda: self._guard("file:///etc/passwd", self.agency))

    def test_unmanaged_relative_path_rejected(self):
        self.assert_http(400, lambda: self._guard("some/relative.png", self.agency))

    def test_blank_and_missing_values_are_ignored(self):
        self._guard("", self.agency)
        self._guard("   ", self.agency)
        self._guard(None, self.agency)

    def test_https_url_accepted(self):
        self._guard(f"https://cdn.example.com/uploads/packages/{self.agency.id}/cover.png", self.agency)

    def test_own_managed_key_accepted(self):
        self._guard(f"uploads/packages/{self.agency.id}/cover.png", self.agency)

    def test_cross_agency_managed_key_rejected(self):
        other_id = self.agency.id + 1
        self.assert_http(403, lambda: self._guard(f"uploads/packages/{other_id}/cover.png", self.agency))

    def test_cross_agency_absolute_url_rejected(self):
        other_id = self.agency.id + 1
        self.assert_http(
            403,
            lambda: self._guard(f"https://cdn.example.com/uploads/packages/{other_id}/cover.png", self.agency),
        )

    def test_admin_is_exempt_from_ownership(self):
        self._guard("uploads/packages/999999/cover.png", None)

    def test_create_rejects_data_url(self):
        self.assert_http(
            400,
            lambda: self.isolate(
                lambda: packages.create_package(
                    self.create_body(self.agency.id, image_url="data:image/png;base64,AAAA"),
                    user=self.owner,
                    db=self.db,
                )
            ),
        )

    def test_create_rejects_cross_agency_image(self):
        other_id = self.agency.id + 1
        self.assert_http(
            403,
            lambda: self.isolate(
                lambda: packages.create_package(
                    self.create_body(self.agency.id, images=[f"uploads/packages/{other_id}/x.png"]),
                    user=self.owner,
                    db=self.db,
                )
            ),
        )

    def test_update_preserves_existing_managed_image_url(self):
        own_url = f"uploads/packages/{self.agency.id}/existing.png"
        pkg = self.seed_package(self.agency.id, image_url=own_url, images=json.dumps([own_url]))
        result = self.isolate(
            lambda: packages.update_package(
                pkg.id,
                self.create_body(self.agency.id, title="Edited", image_url=own_url, images=[own_url]),
                user=self.owner,
                db=self.db,
            )
        )
        self.assertEqual(result.image_url, own_url)
        self.assertEqual(result.images, [own_url])
        self.assertEqual(json.loads(self.raw_row(pkg.id).images), [own_url])


if __name__ == "__main__":
    unittest.main(verbosity=2)
