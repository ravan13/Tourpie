"""Verify personalized recommendations eager-load ``Booking.package`` (C5).

``get_personalized_recommendations`` (``GET /recommendations/personalized``) used
to load every ``Booking`` ORM row for the user and then read
``b.package.destination``. ``Booking.package`` uses the default ``lazy="select"``
relationship, so that read issued one ``SELECT packages.* WHERE id = ?`` per
booking (an N+1). The query now applies ``joinedload(models.Booking.package)``
(a LEFT OUTER JOIN), so bookings with a NULL or dangling ``package_id`` still
return (``b.package`` is ``None``) and no per-booking query is issued.

Endpoint-body statement count becomes constant:
    2 lifecycle scans + 1 bookings JOIN + 1 candidate SELECT = 4
regardless of the booking count. Response serialization (``Package.agency``) is a
separate, out-of-scope N+1 and is deliberately not measured here.

The tests use a disposable in-memory SQLite database and a
``before_cursor_execute`` statement counter - never a production database. The
session is expunged after seeding so the identity map cannot hide the N+1.

Run with:
    backend/.venv/Scripts/python.exe tests/test_recommendations_personalized_eager_loading.py
"""

import datetime
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, event, or_  # noqa: E402
from sqlalchemy.orm import joinedload, sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import recommendations, packages as packages_router  # noqa: E402
from app.routers.packages import _today_utc  # noqa: E402

# 2 lifecycle scans + 1 bookings JOIN + 1 candidate SELECT (the NULL back-fills
# moved to the ``0005_package_null_backfills`` migration).
FIXED_QUERIES = 4
# Empty/zero-booking path: the personalized call runs the lifecycle pass once
# (2 scans); the trending fallback's own lifecycle pass is then suppressed by the
# default 300s process-local throttle (C7 Stage 2 Layer A), so no second pair of
# scans is emitted: 2 lifecycle + 1 bookings + 1 trending SELECT = 4.
TRENDING_FALLBACK_QUERIES = 4
# A lazy many-to-one load of ``Booking.package`` renders exactly:
#   SELECT ... FROM packages WHERE packages.id = ?
# (the fragment is only matched against SELECT statements).
LAZY_PACKAGE_FRAGMENT = "FROM packages WHERE packages.id = ?"


class _StatementCounter:
    """Counts SQL statements emitted through an engine."""

    def __init__(self, engine):
        self.statements = []
        self._engine = engine
        self._handler = self._record
        event.listen(engine, "before_cursor_execute", self._handler)

    def _record(self, conn, cursor, statement, parameters, context, executemany):
        self.statements.append(statement)

    def reset(self):
        self.statements.clear()

    def count(self):
        return len(self.statements)

    def matching(self, fragment):
        return [s for s in self.statements if fragment in s]

    def close(self):
        event.remove(self._engine, "before_cursor_execute", self._handler)


def _legacy_destinations_and_booked_ids(db, user_id):
    """Re-implement the pre-C5 access pattern: one package fetch per booking."""
    bookings = db.query(models.Booking).filter(models.Booking.user_id == user_id).all()
    destinations = []
    booked_ids = []
    for booking in bookings:
        booked_ids.append(booking.package_id)
        package = None
        if booking.package_id is not None:
            package = (
                db.query(models.Package)
                .filter(models.Package.id == booking.package_id)
                .first()
            )
        if package is not None:
            destinations.append(package.destination)
    return destinations, booked_ids


def _legacy_recommendation_ids(db, user_id, limit):
    """Candidate ids produced by the original destination/exclusion logic."""
    destinations, booked_ids = _legacy_destinations_and_booked_ids(db, user_id)
    today = _today_utc()
    rows = (
        db.query(models.Package)
        .filter(models.Package.destination.in_(destinations))
        .filter(~models.Package.id.in_(booked_ids))
        .filter(models.Package.status == "active")
        .filter(or_(models.Package.start_date.is_(None), models.Package.start_date <= today))
        .filter(or_(models.Package.end_date.is_(None), models.Package.end_date >= today))
        .limit(limit)
        .all()
    )
    return {p.id for p in rows}


class _Base(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False, expire_on_commit=False
        )
        self.db = self.Session()
        self.counter = _StatementCounter(self.engine)
        self._seq = 0

    def tearDown(self):
        self.counter.close()
        self.db.close()
        self.engine.dispose()

    # --- seeding ---------------------------------------------------------
    def _agency(self, status="active"):
        self._seq += 1
        agency = models.Agency(
            name=f"Agency {self._seq}",
            contact_email=f"agency{self._seq}@example.com",
            status=status,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def _user(self, email="traveler@example.com"):
        user = models.User(
            email=email,
            hashed_password="x",
            full_name="Traveler",
            role=models.UserRole.USER,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def _package(
        self,
        agency,
        destination="Paris",
        status="active",
        start_date=None,
        end_date=None,
    ):
        package = models.Package(
            title=f"Pkg {self._seq}-{destination}",
            description="d",
            price=100.0,
            status=status,
            destination=destination,
            duration_days=3,
            capacity=2,
            start_date=start_date,
            end_date=end_date,
            agency_id=agency.id if agency else None,
        )
        self.db.add(package)
        self.db.flush()
        self._seq += 1
        return package

    def _booking(self, user, package_id):
        booking = models.Booking(user_id=user.id, package_id=package_id)
        self.db.add(booking)
        return booking

    def _finalize(self):
        self.db.commit()
        # Clear the identity map so nothing is preloaded before the call.
        self.db.expunge_all()

    def _reset_bookings_and_packages(self):
        self.db.query(models.Booking).delete(synchronize_session=False)
        self.db.query(models.Package).delete(synchronize_session=False)
        self.db.commit()
        self.db.expunge_all()

    # --- driving ---------------------------------------------------------
    def _run(self, user_id, limit=5):
        self.counter.reset()
        # Start each request from a clean throttle state so the lifecycle pass
        # runs exactly once at the top of the request; the trending fallback's
        # nested pass is then suppressed by the default 300s process-local
        # interval (C7 Stage 2 Layer A). This keeps the counts deterministic
        # regardless of what ran earlier in the process.
        packages_router._reset_lifecycle_throttle()
        result = recommendations.get_personalized_recommendations(
            user_id=None,
            limit=limit,
            user=SimpleNamespace(id=user_id),
            db=self.db,
        )
        return result, self.counter.count()

    def _ids(self, packages):
        return {p.id for p in packages}

    def _lazy_package_loads(self):
        """Per-booking ``SELECT ... FROM packages WHERE packages.id = ?`` loads."""
        return [
            s
            for s in self.counter.statements
            if s.lstrip().upper().startswith("SELECT") and LAZY_PACKAGE_FRAGMENT in s
        ]


class QueryCountTests(_Base):
    def test_query_count_constant_for_1_10_50_100_distinct_packages(self):
        user = self._user()
        agency = self._agency()
        counts = {}
        for n in (1, 10, 50, 100):
            self._reset_bookings_and_packages()
            for i in range(n):
                booked = self._package(agency, destination="Paris")
                self._booking(user, booked.id)
            # Enough free candidates that no trending top-up runs.
            for i in range(6):
                self._package(agency, destination="Paris")
            self._finalize()

            recs, queries = self._run(user.id, limit=5)
            counts[n] = queries
            self.assertEqual(len(recs), 5)
            # No per-booking lazy load of Booking.package.
            self.assertEqual(self._lazy_package_loads(), [])

        self.assertEqual(counts, {1: FIXED_QUERIES, 10: FIXED_QUERIES,
                                  50: FIXED_QUERIES, 100: FIXED_QUERIES})

    def test_shared_package_across_bookings_uses_single_join(self):
        user = self._user()
        agency = self._agency()
        shared = self._package(agency, destination="Paris")
        for i in range(10):
            self._booking(user, shared.id)
        for i in range(6):
            self._package(agency, destination="Paris")
        self._finalize()

        recs, queries = self._run(user.id, limit=5)

        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(self._lazy_package_loads(), [])
        self.assertTrue(recs)
        self.assertNotIn(shared.id, self._ids(recs))


class PackageRelationshipEdgeCaseTests(_Base):
    def test_null_package_id_is_supported(self):
        user = self._user()
        agency = self._agency()
        real = self._package(agency, destination="Paris")
        self._booking(user, real.id)
        self._booking(user, None)  # NULL package_id
        for i in range(6):
            self._package(agency, destination="Paris")
        self._finalize()

        # Must not raise; the NULL package_id also poisons the NOT IN keyword
        # list, so the pre-existing behaviour falls back to trending.
        recs, _ = self._run(user.id, limit=5)
        expected = recommendations.get_trending_packages(limit=5, db=self.db)
        self.assertEqual(self._ids(recs), self._ids(expected))

    def test_dangling_package_id_missing_relationship(self):
        user = self._user()
        agency = self._agency()
        real = self._package(agency, destination="Paris")
        self._booking(user, real.id)
        self._booking(user, 999999)  # package row does not exist
        for i in range(6):
            self._package(agency, destination="Paris")
        self._finalize()

        recs, queries = self._run(user.id, limit=5)

        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(self._lazy_package_loads(), [])
        # Dangling booking contributes no destination but keeps working.
        self.assertTrue(recs)
        self.assertNotIn(real.id, self._ids(recs))

    def test_duplicate_destinations(self):
        user = self._user()
        agency = self._agency()
        for i in range(3):
            self._booking(user, self._package(agency, destination="Paris").id)
        for i in range(6):
            self._package(agency, destination="Paris")
        self._finalize()

        recs, queries = self._run(user.id, limit=5)

        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(len(recs), 5)

    def test_null_destination_on_booked_package(self):
        user = self._user()
        agency = self._agency()
        self._booking(user, self._package(agency, destination=None).id)
        self._booking(user, self._package(agency, destination="Paris").id)
        for i in range(6):
            self._package(agency, destination="Paris")
        self._finalize()

        recs, queries = self._run(user.id, limit=5)

        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(len(recs), 5)


class FallbackTests(_Base):
    def _seed_trending(self, agency, limit=3):
        """Packages with bookings so the trending query alone fills ``limit``."""
        other = self._user(email="other@example.com")
        for i in range(limit):
            package = self._package(agency, destination="Rome")
            self._booking(other, package.id)
        return other

    def test_zero_bookings_falls_back_to_trending(self):
        user = self._user()
        agency = self._agency()
        self._seed_trending(agency, limit=3)
        self._finalize()

        recs, queries = self._run(user.id, limit=3)
        expected = recommendations.get_trending_packages(limit=3, db=self.db)

        self.assertEqual(self._ids(recs), self._ids(expected))
        self.assertEqual(queries, TRENDING_FALLBACK_QUERIES)

    def test_empty_booked_destinations_falls_back_to_trending(self):
        user = self._user()
        agency = self._agency()
        self._seed_trending(agency, limit=3)
        # Bookings that resolve to no destination at all.
        self._booking(user, 888888)
        self._booking(user, 777777)
        self._finalize()

        recs, _ = self._run(user.id, limit=3)
        expected = recommendations.get_trending_packages(limit=3, db=self.db)

        self.assertEqual(self._ids(recs), self._ids(expected))


class CandidateFilterTests(_Base):
    def test_status_and_date_filters_are_preserved(self):
        user = self._user()
        agency = self._agency()
        self._booking(user, self._package(agency, destination="Paris").id)

        valid = self._package(agency, destination="Paris")
        self._package(agency, destination="Paris", status="draft")
        self._package(agency, destination="Paris", status="expired")
        self._package(
            agency, destination="Paris",
            start_date=datetime.date.today() + datetime.timedelta(days=5),
        )
        self._package(
            agency, destination="Paris",
            end_date=datetime.date.today() - datetime.timedelta(days=5),
        )
        self._finalize()

        recs, _ = self._run(user.id, limit=1)

        # The past ``end_date`` package is also auto-expired by the lifecycle
        # maintenance, which adds its own statements, so only the candidate
        # result is asserted here.
        self.assertEqual(self._lazy_package_loads(), [])
        self.assertEqual([p.id for p in recs], [valid.id])

    def test_already_booked_package_ids_are_excluded(self):
        user = self._user()
        agency = self._agency()
        booked = self._package(agency, destination="Paris")
        self._booking(user, booked.id)
        free = self._package(agency, destination="Paris")
        self._finalize()

        recs, queries = self._run(user.id, limit=1)

        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual([p.id for p in recs], [free.id])
        self.assertNotIn(booked.id, self._ids(recs))

    def test_limit_is_respected(self):
        user = self._user()
        agency = self._agency()
        self._booking(user, self._package(agency, destination="Paris").id)
        for i in range(6):
            self._package(agency, destination="Paris")
        self._finalize()

        recs, queries = self._run(user.id, limit=2)

        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(len(recs), 2)


class LegacyParityTests(_Base):
    def test_mixed_dataset_matches_legacy_recommendation_ids(self):
        user = self._user()
        agency = self._agency()
        # Bookings across two destinations, with duplicates and a dangling id.
        self._booking(user, self._package(agency, destination="Paris").id)
        self._booking(user, self._package(agency, destination="Paris").id)
        self._booking(user, self._package(agency, destination="Rome").id)
        self._booking(user, 555555)  # missing package row
        # Candidates spread across both booked destinations.
        for i in range(4):
            self._package(agency, destination="Paris")
        for i in range(4):
            self._package(agency, destination="Rome")
        self._finalize()

        recs, _ = self._run(user.id, limit=2)
        expected = _legacy_recommendation_ids(self.db, user.id, 2)

        self.assertEqual(self._ids(recs), expected)
        self.assertEqual(len(recs), 2)


class ResponseStructureTests(_Base):
    def test_serialized_response_structure_is_unchanged(self):
        user = self._user()
        agency = self._agency()
        self._booking(user, self._package(agency, destination="Paris").id)
        for i in range(6):
            self._package(agency, destination="Paris")
        self._finalize()

        recs, _ = self._run(user.id, limit=5)
        payload = schemas.Package.model_validate(recs[0])

        self.assertEqual(set(payload.model_dump().keys()), set(schemas.Package.model_fields))
        self.assertEqual(payload.status, "active")
        self.assertIsNotNone(payload.agency_id)


class DetachedInstanceTests(_Base):
    def test_package_destination_available_after_expunge(self):
        user = self._user()
        agency = self._agency()
        with_package = self._package(agency, destination="Paris")
        self._booking(user, with_package.id)
        self._booking(user, 424242)  # missing relationship -> None
        self._finalize()

        # Reproduce the endpoint's query, then detach before touching ``.package``.
        bookings = (
            self.db.query(models.Booking)
            .options(joinedload(models.Booking.package))
            .filter(models.Booking.user_id == user.id)
            .all()
        )
        self.db.expunge_all()
        self.counter.reset()

        destinations = [b.package.destination for b in bookings if b.package]

        self.assertEqual(self.counter.count(), 0)
        self.assertEqual(destinations, ["Paris"])
        self.assertEqual(
            [b.package for b in bookings if b.package_id == 424242], [None]
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
