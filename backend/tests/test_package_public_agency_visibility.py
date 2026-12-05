"""Public package visibility is restricted to canonically active agencies.

Sprint 2 Step 9 Phase 5. Public package discovery endpoints never expose a
package whose owning ``Agency`` is not canonically ``active``:

  * ``GET /packages/``            (``packages.get_packages``)
  * ``GET /packages/search``      (``packages.search_packages``)
  * ``GET /packages/{id}``        (``packages.get_package`` -> 404)
  * ``GET /recommendations/...``  (trending / top-rated / personalized)

A suspended agency's packages can keep ``Package.status == "active"``, so the
package status alone is not sufficient: the owning agency's status must also be
``active``. Only the canonical ``active`` status is exposed; ``pending`` /
``rejected`` / ``suspended`` / ``deleted`` (and a package with no owning agency)
are hidden.

Agency self-service (``GET /packages/agency/me``) and admin management are
unchanged, and suspension/restoration never rewrites ``Package.status``.

These tests use a disposable in-memory SQLite database and invoke the router
handlers directly in-process. No production database is contacted.
"""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import packages, recommendations  # noqa: E402

ACTIVE = models.AgencyStatus.ACTIVE.value
PENDING = models.AgencyStatus.PENDING.value
REJECTED = models.AgencyStatus.REJECTED.value
SUSPENDED = models.AgencyStatus.SUSPENDED.value
DELETED = models.AgencyStatus.DELETED.value

NON_ACTIVE_STATUSES = (PENDING, REJECTED, SUSPENDED, DELETED)

PASSWORD = "StrongPass1"


class PublicPackageVisibilityBase(unittest.TestCase):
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
    def seed_agency(self, status=ACTIVE, name="Agency"):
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

    def seed_package(
        self,
        agency_id,
        title="Package",
        status="active",
        price=100.0,
        destination="Baku",
        start_date=None,
        end_date=None,
    ):
        pkg = models.Package(
            title=title,
            description="d",
            price=price,
            status=status,
            destination=destination,
            duration_days=3,
            capacity=2,
            agency_id=agency_id,
            start_date=start_date,
            end_date=end_date,
        )
        self.db.add(pkg)
        self.db.commit()
        self.db.refresh(pkg)
        return pkg

    def seed_user(self, role, agency_id=None, email=None):
        self._seq += 1
        user = models.User(
            email=email or f"u{self._seq}@example.com",
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name=f"User {self._seq}",
            role=models.UserRole(role) if isinstance(role, str) else role,
            agency_id=agency_id,
            is_verified=True,
            is_email_verified=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def reset_data(self):
        self.db.expunge_all()
        self.db.query(models.Review).delete()
        self.db.query(models.Booking).delete()
        self.db.query(models.Package).delete()
        self.db.query(models.Agency).delete()
        self.db.commit()

    # -- invocation -------------------------------------------------------
    def isolate(self, fn):
        """Run ``fn`` with no dirty ORM state (``format_package`` rewrites JSON)."""
        self.db.expunge_all()
        try:
            return fn()
        finally:
            self.db.expunge_all()

    def public_list(self, **kwargs):
        params = {"skip": 0, "limit": 100}
        params.update(kwargs)
        return self.isolate(lambda: packages.get_packages(db=self.db, **params))

    def public_search(self, **kwargs):
        params = {"sort_by": "cheapest"}
        params.update(kwargs)
        return self.isolate(lambda: packages.search_packages(db=self.db, **params))

    def public_detail(self, package_id, user=None):
        return self.isolate(
            lambda: packages.get_package(package_id, user=user, db=self.db)
        )

    def detail_ids(self, package_id, user=None):
        """Return ``None`` when the detail endpoint raises 404."""
        try:
            return self.public_detail(package_id, user=user).id
        except HTTPException as exc:
            self.assertEqual(exc.status_code, 404)
            return None

    @staticmethod
    def ids(items):
        return sorted(p.id for p in items)


class ActiveAgencyVisibilityTests(PublicPackageVisibilityBase):
    def test_active_package_with_active_agency_is_publicly_visible(self):
        agency = self.seed_agency(ACTIVE)
        pkg = self.seed_package(agency.id, title="Visible")

        self.assertEqual(self.ids(self.public_list()), [pkg.id])
        self.assertEqual(self.ids(self.public_search()), [pkg.id])
        self.assertEqual(self.detail_ids(pkg.id), pkg.id)

    def test_package_without_owning_agency_is_not_publicly_visible(self):
        pkg = self.seed_package(None, title="Orphan")

        self.assertEqual(self.public_list(), [])
        self.assertEqual(self.public_search(), [])
        self.assertIsNone(self.detail_ids(pkg.id))

    def test_package_with_draft_status_is_not_visible_even_with_active_agency(self):
        agency = self.seed_agency(ACTIVE)
        visible = self.seed_package(agency.id, title="Visible")
        self.seed_package(agency.id, title="Draft", status="draft")

        # Only Package.status="active" remains publicly listed (pre-existing rule).
        self.assertEqual(self.ids(self.public_list()), [visible.id])


class NonActiveAgencyVisibilityTests(PublicPackageVisibilityBase):
    def _assert_hidden(self, status_value):
        self.reset_data()
        agency = self.seed_agency(status_value)
        pkg = self.seed_package(agency.id, title="Hidden")

        self.assertEqual(self.public_list(), [])
        self.assertEqual(self.public_search(), [])
        self.assertIsNone(self.detail_ids(pkg.id))
        return pkg

    def test_active_package_with_suspended_agency_is_not_visible(self):
        self._assert_hidden(SUSPENDED)

    def test_active_package_with_pending_agency_is_not_visible(self):
        self._assert_hidden(PENDING)

    def test_active_package_with_rejected_agency_is_not_visible(self):
        self._assert_hidden(REJECTED)

    def test_package_of_deleted_agency_is_not_visible(self):
        self._assert_hidden(DELETED)

    def test_public_detail_returns_404_for_every_non_active_agency(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                self._assert_hidden(status_value)

    def test_non_active_agency_hidden_alongside_a_visible_active_package(self):
        visible_agency = self.seed_agency(ACTIVE)
        visible = self.seed_package(visible_agency.id, title="Visible")
        for status_value in NON_ACTIVE_STATUSES:
            agency = self.seed_agency(status_value)
            self.seed_package(agency.id, title=f"Hidden {status_value}")

        self.assertEqual(self.ids(self.public_list()), [visible.id])
        self.assertEqual(self.ids(self.public_search()), [visible.id])


class RecommendationFeedVisibilityTests(PublicPackageVisibilityBase):
    def test_trending_and_top_rated_exclude_non_active_agencies(self):
        active = self.seed_agency(ACTIVE)
        visible = self.seed_package(active.id, title="Visible")
        for status_value in NON_ACTIVE_STATUSES:
            agency = self.seed_agency(status_value)
            self.seed_package(agency.id, title=f"Hidden {status_value}")

        trending = self.isolate(
            lambda: recommendations.get_trending_packages(limit=10, db=self.db)
        )
        top_rated = self.isolate(
            lambda: recommendations.get_top_rated_packages(limit=10, db=self.db)
        )

        self.assertEqual(self.ids(trending), [visible.id])
        self.assertEqual(self.ids(top_rated), [visible.id])

    def test_personalized_excludes_non_active_agencies(self):
        active = self.seed_agency(ACTIVE)
        suspended = self.seed_agency(SUSPENDED)
        user = self.seed_user("user")

        booked = self.seed_package(active.id, title="Booked", destination="Baku")
        self.db.add(models.Booking(user_id=user.id, package_id=booked.id))
        self.db.commit()

        candidate = self.seed_package(active.id, title="Candidate", destination="Baku")
        hidden = self.seed_package(suspended.id, title="Hidden", destination="Baku")

        # ``limit=1`` keeps the trending top-up from running (it would otherwise
        # legitimately re-add the booked package, which is excluded from the
        # personalized candidate query but not from the trending fallback).
        recs = self.isolate(
            lambda: recommendations.get_personalized_recommendations(
                user_id=None, limit=1, user=user, db=self.db
            )
        )
        ids = self.ids(recs)
        self.assertIn(candidate.id, ids)
        self.assertNotIn(hidden.id, ids)
        self.assertNotIn(booked.id, ids)

    def test_trending_includes_active_agency_package_with_bookings(self):
        active = self.seed_agency(ACTIVE)
        suspended = self.seed_agency(SUSPENDED)
        booked_visible = self.seed_package(active.id, title="Visible", destination="Rome")
        booked_hidden = self.seed_package(suspended.id, title="Hidden", destination="Rome")
        other = self.seed_user("user")
        self.db.add(models.Booking(user_id=other.id, package_id=booked_visible.id))
        self.db.add(models.Booking(user_id=other.id, package_id=booked_hidden.id))
        self.db.commit()

        trending = self.isolate(
            lambda: recommendations.get_trending_packages(limit=10, db=self.db)
        )

        self.assertEqual(self.ids(trending), [booked_visible.id])


class SelfServiceAndAdminVisibilityTests(PublicPackageVisibilityBase):
    def test_agency_owner_still_accesses_own_packages(self):
        agency = self.seed_agency(ACTIVE)
        owner = self.seed_user("agency", agency_id=agency.id)
        visible = self.seed_package(agency.id, title="Visible")
        draft = self.seed_package(agency.id, title="Draft", status="draft")

        listed = self.isolate(
            lambda: packages.list_my_agency_packages(
                user=owner,
                db=self.db,
                skip=0,
                limit=100,
                status_filter=None,
                sortBy="date",
                sortOrder="desc",
            )
        )
        # Self-service listing is not filtered by public visibility (drafts included).
        self.assertEqual(sorted(p.title for p in listed), ["Draft", "Visible"])

        # The owner can still open their own package detail (owner bypass).
        self.assertEqual(self.detail_ids(visible.id, user=owner), visible.id)

    def test_admin_still_manages_packages_of_non_active_agency(self):
        agency = self.seed_agency(SUSPENDED)
        admin = self.seed_user("admin")
        pkg = self.seed_package(agency.id, title="Managed")

        listed = self.isolate(
            lambda: packages.list_my_agency_packages(
                user=admin,
                db=self.db,
                skip=0,
                limit=100,
                status_filter=None,
                sortBy="date",
                sortOrder="desc",
            )
        )
        self.assertEqual(self.ids(listed), [pkg.id])

        # Admin detail is unrestricted...
        self.assertEqual(self.detail_ids(pkg.id, user=admin), pkg.id)
        # ...while the same package stays invisible to the public.
        self.assertEqual(self.public_list(), [])
        self.assertIsNone(self.detail_ids(pkg.id))


class RestoreAndStatusIntegrityTests(PublicPackageVisibilityBase):
    def test_restoring_agency_restores_public_visibility(self):
        agency = self.seed_agency(SUSPENDED)
        pkg = self.seed_package(agency.id, title="P")

        self.assertEqual(self.public_list(), [])
        self.assertIsNone(self.detail_ids(pkg.id))

        # ``isolate()`` expunged the session, so the fixture instance is now
        # detached; persist the status change through a live query instead of
        # mutating a detached object (which SQLAlchemy would silently ignore).
        self.db.query(models.Agency).filter(models.Agency.id == agency.id).update(
            {"status": ACTIVE}
        )
        self.db.commit()
        self.db.expire_all()

        self.assertEqual(self.ids(self.public_list()), [pkg.id])
        self.assertEqual(self.detail_ids(pkg.id), pkg.id)

    def test_suspend_and_restore_do_not_change_package_status(self):
        agency = self.seed_agency(ACTIVE)
        pkg = self.seed_package(agency.id, title="P", status="active")

        agency.status = SUSPENDED
        self.db.commit()
        self.db.expire_all()
        self.assertEqual(
            self.db.query(models.Package).filter(models.Package.id == pkg.id).one().status,
            "active",
        )

        agency.status = ACTIVE
        self.db.commit()
        self.db.expire_all()
        self.assertEqual(
            self.db.query(models.Package).filter(models.Package.id == pkg.id).one().status,
            "active",
        )


class ExistingFilterParityTests(PublicPackageVisibilityBase):
    def test_price_filter_and_pagination_still_apply(self):
        agency = self.seed_agency(ACTIVE)
        hidden = self.seed_agency(SUSPENDED)
        cheap = self.seed_package(agency.id, title="Cheap", price=10.0)
        mid = self.seed_package(agency.id, title="Mid", price=50.0)
        expensive = self.seed_package(agency.id, title="Expensive", price=500.0)
        # A matching row owned by a suspended agency must never leak in.
        self.seed_package(hidden.id, title="Hidden", price=50.0)

        self.assertEqual(
            self.ids(self.public_search()),
            sorted([cheap.id, mid.id, expensive.id]),
        )
        self.assertEqual(
            self.ids(self.public_search(max_budget=100, people=1)),
            sorted([cheap.id, mid.id]),
        )

        paged = self.public_search(skip=1, limit=1)
        self.assertEqual([p.id for p in paged], [mid.id])

    def test_date_filter_still_applies(self):
        agency = self.seed_agency(ACTIVE)
        hidden = self.seed_agency(SUSPENDED)
        today = packages._today_utc()
        far = today + datetime.timedelta(days=200)
        near = today + datetime.timedelta(days=5)

        wide = self.seed_package(agency.id, title="Wide", end_date=far)
        self.seed_package(agency.id, title="Narrow", end_date=near)
        # Suspended agency's wide-window package must stay hidden.
        self.seed_package(hidden.id, title="HiddenWide", end_date=far)

        depart = (today + datetime.timedelta(days=30)).isoformat()
        self.assertEqual(self.ids(self.public_search(depart_date=depart)), [wide.id])

    def test_get_packages_pagination_applies_to_public_subset(self):
        agency = self.seed_agency(ACTIVE)
        hidden = self.seed_agency(SUSPENDED)
        # Distinct created_at so the ordering is deterministic.
        base = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        titles = []
        for i in range(4):
            pkg = self.seed_package(agency.id, title=f"P{i}")
            pkg.created_at = base + datetime.timedelta(days=i)
            titles.append(pkg.title)
        self.db.add(
            models.Package(
                title="Hidden",
                description="d",
                price=100.0,
                status="active",
                destination="Baku",
                duration_days=3,
                capacity=2,
                agency_id=hidden.id,
                created_at=base + datetime.timedelta(days=10),
            )
        )
        self.db.commit()

        page = self.public_list(skip=1, limit=2)
        # created_at DESC -> P3, P2, P1, P0; slice [1:3] -> P2, P1.
        self.assertEqual([p.title for p in page], ["P2", "P1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
