"""PostgreSQL-backed integration tests for the Review system.

These tests exercise the real Review endpoints against a **dedicated, disposable
PostgreSQL database** so that the booking-eligibility rules and the hidden-review
filters are proven against PostgreSQL itself (not only against the in-memory
SQLite harness used by the rest of the suite).

Safety design (read before enabling):

* The database is supplied **only** through ``TOURPIE_TEST_DATABASE_URL``. There
  is deliberately **no fallback** to ``DATABASE_URL`` or any ``.env`` value, so a
  developer's real database can never be reached accidentally.
* Before connecting, the URL is validated to require:
    - a ``postgresql`` scheme,
    - a loopback host (``127.0.0.1`` / ``localhost`` / ``::1``),
    - a database name starting with ``tourpie_review_it_`` (so ``tourpie`` and
      ``postgres`` - and any other database - are refused),
    - a non-production / non-staging environment.
* If the variable is unset - or the database is simply not reachable - the
  PostgreSQL suite is **skipped** with a clear reason. Nothing is guessed.
* Every test runs inside one outer transaction that is **rolled back** at
  teardown, using a connection-bound session with
  ``join_transaction_mode="create_savepoint"``. The application code's own
  ``commit()`` calls therefore commit only an inner savepoint; the outer
  transaction is always rolled back, so no row - in the test tables or anywhere -
  survives the test. Unrelated databases are never touched.
* Only the schema for the ORM models is created (``Base.metadata.create_all``,
  idempotent, ``checkfirst``). No database and no role is ever created or
  dropped, and no migration is run.

Enable the suite by pointing at a throwaway database, e.g. (PowerShell, current
session only - never written to ``.env``)::

    $env:TOURPIE_TEST_DATABASE_URL = 'postgresql://USER:PASSWORD@127.0.0.1:5432/tourpie_review_it_local'
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_review_postgres_integration

Without that variable the whole PostgreSQL integration class is skipped and only
the URL-validation tests below run.

Run with:
    backend/.venv/Scripts/python.exe tests/test_review_postgres_integration.py
"""

import datetime
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies as agencies_router  # noqa: E402
from app.routers import packages as packages_router  # noqa: E402
from app.routers import recommendations as recommendations_router  # noqa: E402

TEST_URL_ENV = "TOURPIE_TEST_DATABASE_URL"
REQUIRED_DB_PREFIX = "tourpie_review_it_"
FORBIDDEN_DB_NAMES = {"tourpie", "postgres"}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
FORBIDDEN_ENVIRONMENTS = {"prod", "production", "staging", "stage"}

# Booking statuses that grant review eligibility (packages.create_review).
ELIGIBLE_STATUSES = (
    models.BookingStatus.COMPLETED.value,
    models.BookingStatus.CONFIRMED.value,
    models.BookingStatus.IN_PROGRESS.value,
)
INELIGIBLE_STATUSES = (
    models.BookingStatus.PENDING.value,
    models.BookingStatus.CANCELLED.value,
)

_ENGINE = None
_SKIP_REASON = None


# --- URL validation ---------------------------------------------------------

def _environment_name() -> str:
    return (
        os.getenv("TOURPIE_ENV")
        or os.getenv("ENVIRONMENT")
        or os.getenv("ENV")
        or "development"
    ).strip().lower()


def _validate_test_database_url():
    """Validate ``TOURPIE_TEST_DATABASE_URL`` without connecting.

    Returns ``(url_object, None)`` when the URL is safe to use, or
    ``(None, reason)`` describing why it was refused. The URL value itself is
    never included in a reason message, so credentials cannot leak into output.
    """
    raw = os.environ.get(TEST_URL_ENV, "")
    if not raw.strip():
        return None, (
            f"{TEST_URL_ENV} is not set; the PostgreSQL review integration suite "
            "is skipped. Set it to a disposable local database whose name starts "
            f"with '{REQUIRED_DB_PREFIX}' to enable it."
        )

    try:
        parsed = make_url(raw.strip())
    except Exception:
        return None, (
            f"{TEST_URL_ENV} is not a parseable SQLAlchemy URL (value withheld)."
        )

    if parsed.get_backend_name() != "postgresql":
        return None, (
            f"{TEST_URL_ENV} must use a 'postgresql' scheme "
            f"(got '{parsed.get_backend_name()}')."
        )

    host = (parsed.host or "").lower()
    if host not in LOOPBACK_HOSTS:
        return None, (
            f"{TEST_URL_ENV} must target a loopback host "
            f"(allowed: {', '.join(sorted(LOOPBACK_HOSTS))}); remote hosts and "
            "hosted databases are refused."
        )

    name = parsed.database or ""
    if name in FORBIDDEN_DB_NAMES:
        return None, (
            f"{TEST_URL_ENV} must not point at the '{name}' database."
        )
    if not name.startswith(REQUIRED_DB_PREFIX):
        return None, (
            f"{TEST_URL_ENV} database name must start with '{REQUIRED_DB_PREFIX}' "
            "(value withheld)."
        )

    env_name = _environment_name()
    if env_name in FORBIDDEN_ENVIRONMENTS:
        return None, (
            f"Refusing to run against a '{env_name}' environment "
            f"(from TOURPIE_ENV/ENVIRONMENT/ENV)."
        )

    return parsed, None


@contextmanager
def _temporary_env(**values):
    """Temporarily set/clear process env vars (never writes any ``.env`` file)."""
    saved = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def setUpModule():
    """Connect and prepare the disposable schema, or record a skip reason."""
    global _ENGINE, _SKIP_REASON

    parsed, reason = _validate_test_database_url()
    if parsed is None:
        _SKIP_REASON = reason
        return

    engine = create_engine(parsed, pool_pre_ping=True, future=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except OperationalError:
        engine.dispose()
        _SKIP_REASON = (
            "the configured disposable PostgreSQL database could not be reached "
            "(connection details withheld). Verify the local server is running and "
            f"{TEST_URL_ENV} is correct."
        )
        return

    # Schema only (idempotent). No database/role is created or dropped.
    Base.metadata.create_all(engine)
    _ENGINE = engine


def tearDownModule():
    if _ENGINE is not None:
        _ENGINE.dispose()


# --- URL validation tests (always run, no database needed) ------------------

class TestDatabaseUrlValidation(unittest.TestCase):
    """Prove the safety validator refuses unsafe URLs (pure, no connection)."""

    _VALID = "postgresql://tester:secret@127.0.0.1:5432/tourpie_review_it_local"

    def test_valid_disposable_loopback_url_is_accepted(self):
        with _temporary_env(**{TEST_URL_ENV: self._VALID, "TOURPIE_ENV": "development"}):
            parsed, reason = _validate_test_database_url()
        self.assertIsNone(reason)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.get_backend_name(), "postgresql")

    def test_missing_variable_is_refused(self):
        with _temporary_env(**{TEST_URL_ENV: None}):
            parsed, reason = _validate_test_database_url()
        self.assertIsNone(parsed)
        self.assertIn(TEST_URL_ENV, reason)

    def test_non_postgres_scheme_is_refused(self):
        with _temporary_env(**{TEST_URL_ENV: "sqlite:///tourpie_review_it_x.db"}):
            parsed, reason = _validate_test_database_url()
        self.assertIsNone(parsed)
        self.assertIn("scheme", reason)

    def test_remote_host_is_refused(self):
        url = "postgresql://tester:secret@db.example.com:5432/tourpie_review_it_x"
        with _temporary_env(**{TEST_URL_ENV: url}):
            parsed, reason = _validate_test_database_url()
        self.assertIsNone(parsed)
        self.assertIn("loopback", reason)

    def test_production_database_name_is_refused(self):
        url = "postgresql://tester:secret@127.0.0.1:5432/tourpie"
        with _temporary_env(**{TEST_URL_ENV: url}):
            parsed, reason = _validate_test_database_url()
        self.assertIsNone(parsed)
        self.assertTrue("tourpie" in reason)

    def test_postgres_database_name_is_refused(self):
        url = "postgresql://tester:secret@127.0.0.1:5432/postgres"
        with _temporary_env(**{TEST_URL_ENV: url}):
            parsed, reason = _validate_test_database_url()
        self.assertIsNone(parsed)
        self.assertIn("postgres", reason)

    def test_non_prefixed_database_name_is_refused(self):
        url = "postgresql://tester:secret@127.0.0.1:5432/some_other_db"
        with _temporary_env(**{TEST_URL_ENV: url}):
            parsed, reason = _validate_test_database_url()
        self.assertIsNone(parsed)
        self.assertIn(REQUIRED_DB_PREFIX, reason)

    def test_production_environment_is_refused(self):
        with _temporary_env(**{TEST_URL_ENV: self._VALID, "TOURPIE_ENV": "production"}):
            parsed, reason = _validate_test_database_url()
        self.assertIsNone(parsed)
        self.assertIn("environment", reason)

    def test_validation_error_never_contains_credentials(self):
        url = "postgresql://tester:sup3rsecret@127.0.0.1:5432/tourpie"
        with _temporary_env(**{TEST_URL_ENV: url}):
            _, reason = _validate_test_database_url()
        self.assertNotIn("sup3rsecret", reason)
        self.assertNotIn("tester", reason)


# --- PostgreSQL integration base --------------------------------------------

class _PostgresReviewTestCase(unittest.TestCase):
    """Base class: one rolled-back transaction + connection-bound session."""

    def setUp(self):
        if _ENGINE is None:
            self.skipTest(_SKIP_REASON or "PostgreSQL test engine unavailable")

        self.connection = _ENGINE.connect()
        # Outer transaction: everything a test does is rolled back at teardown.
        self.transaction = self.connection.begin()
        self.Session = sessionmaker(
            bind=self.connection,
            join_transaction_mode="create_savepoint",
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        try:
            self.transaction.rollback()
        finally:
            self.connection.close()

    # --- record factories ------------------------------------------------
    def _agency(self, name, status="active"):
        agency = models.Agency(
            name=name,
            description=f"{name} description",
            contact_email=f"{name.lower()}@example.com",
            status=status,
        )
        self.db.add(agency)
        self.db.flush()
        return agency

    def _package(self, title, agency_id, price=100.0, status="active"):
        today = datetime.date.today()
        package = models.Package(
            title=title,
            description="description",
            price=price,
            status=status,
            destination="Baku",
            duration_days=3,
            capacity=2,
            agency_id=agency_id,
            start_date=today - datetime.timedelta(days=1),
            end_date=today + datetime.timedelta(days=30),
        )
        self.db.add(package)
        self.db.flush()
        return package

    def _user(self, email, role=models.UserRole.USER, agency_id=None):
        user = models.User(
            email=email,
            hashed_password="not-a-real-hash",
            full_name="Integration Tester",
            role=role,
            agency_id=agency_id,
            is_verified=True,
        )
        self.db.add(user)
        self.db.flush()
        return user

    def _booking(self, user_id, package_id, status):
        booking = models.Booking(
            user_id=user_id,
            package_id=package_id,
            status=status,
            number_of_people=1,
            total_price=100.0,
        )
        self.db.add(booking)
        self.db.flush()
        return booking

    def _review(self, user_id, package_id, rating, comment="ok", is_hidden=False):
        review = models.Review(
            user_id=user_id,
            package_id=package_id,
            rating=rating,
            comment=comment,
            is_hidden=is_hidden,
        )
        self.db.add(review)
        self.db.flush()
        return review

    def _count_reviews(self, package_id, user_id):
        return (
            self.db.query(models.Review)
            .filter(models.Review.package_id == package_id)
            .filter(models.Review.user_id == user_id)
            .count()
        )


class TestPostgresConnectivity(_PostgresReviewTestCase):
    """Confirm the suite really talks to PostgreSQL with the ORM schema."""

    def test_engine_is_postgresql(self):
        self.assertEqual(_ENGINE.dialect.name, "postgresql")

    def test_reviews_table_exists(self):
        row = self.connection.execute(
            text("SELECT to_regclass('reviews')")
        ).scalar()
        self.assertIsNotNone(row)

    def test_row_round_trip_is_real_postgresql(self):
        agency = self._agency("ConnectivityAgency")
        package = self._package("Connectivity", agency.id)
        user = self._user("connectivity@example.com")
        self._review(user.id, package.id, rating=4, comment="round trip")
        self.db.flush()

        raw = self.connection.execute(
            text(
                "SELECT rating, comment FROM reviews "
                "WHERE package_id = :pid AND user_id = :uid"
            ),
            {"pid": package.id, "uid": user.id},
        ).one()
        self.assertEqual(raw.rating, 4)
        self.assertEqual(raw.comment, "round trip")


class TestReviewCreationEligibleBooking(_PostgresReviewTestCase):
    def test_create_with_each_eligible_status(self):
        for status in ELIGIBLE_STATUSES:
            with self.subTest(status=status):
                agency = self._agency(f"AgencyCreate-{status}")
                package = self._package(f"Create-{status}", agency.id)
                user = self._user(f"create-{status}@example.com")
                self._booking(user.id, package.id, status)

                result = packages_router.create_review(
                    package_id=package.id,
                    body=schemas.ReviewCreate(package_id=package.id, rating=5, comment="great"),
                    user=user,
                    db=self.db,
                )

                self.assertEqual(result.rating, 5)
                self.assertEqual(result.comment, "great")
                self.assertFalse(result.is_hidden)
                self.assertEqual(self._count_reviews(package.id, user.id), 1)


class TestReviewUpdateEligibleBooking(_PostgresReviewTestCase):
    def test_update_with_eligible_booking(self):
        agency = self._agency("AgencyUpdate")
        package = self._package("Update", agency.id)
        user = self._user("update@example.com")
        self._booking(user.id, package.id, models.BookingStatus.COMPLETED.value)
        existing = self._review(user.id, package.id, rating=2, comment="meh")

        result = packages_router.create_review(
            package_id=package.id,
            body=schemas.ReviewCreate(package_id=package.id, rating=5, comment="better"),
            user=user,
            db=self.db,
        )

        self.assertEqual(result.id, existing.id)
        self.assertEqual(result.rating, 5)
        self.assertEqual(result.comment, "better")
        self.assertFalse(result.is_hidden)
        # Upsert: still exactly one review row for this user/package.
        self.assertEqual(self._count_reviews(package.id, user.id), 1)


class TestRejectCreationWithoutEligibleBooking(_PostgresReviewTestCase):
    def test_create_without_eligible_booking_is_403(self):
        for status in INELIGIBLE_STATUSES:
            with self.subTest(status=status):
                agency = self._agency(f"AgencyRejectCreate-{status}")
                package = self._package(f"RejectCreate-{status}", agency.id)
                user = self._user(f"reject-create-{status}@example.com")
                self._booking(user.id, package.id, status)

                with self.assertRaises(HTTPException) as ctx:
                    packages_router.create_review(
                        package_id=package.id,
                        body=schemas.ReviewCreate(
                            package_id=package.id, rating=5, comment="nope"
                        ),
                        user=user,
                        db=self.db,
                    )

                self.assertEqual(ctx.exception.status_code, 403)
                self.assertEqual(ctx.exception.detail, "Booking required to review")
                self.assertEqual(self._count_reviews(package.id, user.id), 0)

    def test_create_without_any_booking_is_403(self):
        agency = self._agency("AgencyNoBooking")
        package = self._package("NoBooking", agency.id)
        user = self._user("no-booking@example.com")

        with self.assertRaises(HTTPException) as ctx:
            packages_router.create_review(
                package_id=package.id,
                body=schemas.ReviewCreate(package_id=package.id, rating=5, comment="nope"),
                user=user,
                db=self.db,
            )

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(self._count_reviews(package.id, user.id), 0)


class TestRejectUpdateWithoutEligibleBooking(_PostgresReviewTestCase):
    def test_update_without_eligible_booking_is_403_and_leaves_review_untouched(self):
        agency = self._agency("AgencyRejectUpdate")
        package = self._package("RejectUpdate", agency.id)
        user = self._user("reject-update@example.com")
        self._booking(user.id, package.id, models.BookingStatus.CANCELLED.value)
        existing = self._review(user.id, package.id, rating=2, comment="original")

        with self.assertRaises(HTTPException) as ctx:
            packages_router.create_review(
                package_id=package.id,
                body=schemas.ReviewCreate(
                    package_id=package.id, rating=5, comment="hijack"
                ),
                user=user,
                db=self.db,
            )

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Booking required to review")

        self.db.expire_all()
        reloaded = (
            self.db.query(models.Review)
            .filter(models.Review.id == existing.id)
            .one()
        )
        self.assertEqual(reloaded.rating, 2)
        self.assertEqual(reloaded.comment, "original")


class TestHiddenReviewExcludedFromPublicResults(_PostgresReviewTestCase):
    def test_public_listing_excludes_hidden_reviews(self):
        agency = self._agency("AgencyPublic")
        package = self._package("Public", agency.id)
        visible_author = self._user("visible@example.com")
        hidden_author = self._user("hidden@example.com")
        visible = self._review(visible_author.id, package.id, rating=5, comment="visible")
        self._review(hidden_author.id, package.id, rating=1, comment="hidden", is_hidden=True)

        results = packages_router.get_package_reviews(package_id=package.id, db=self.db)

        ids = [r.id for r in results]
        self.assertEqual(ids, [visible.id])


class TestHiddenReviewExcludedFromTopRated(_PostgresReviewTestCase):
    def test_hidden_reviews_do_not_rank_a_package(self):
        agency = self._agency("AgencyTopRated")
        visible_package = self._package("TopRatedVisible", agency.id)
        hidden_package = self._package("TopRatedHidden", agency.id)
        author_v = self._user("top-visible@example.com")
        author_h = self._user("top-hidden@example.com")

        # The hidden-review package would out-rank the visible one (5 > 4) if
        # hidden reviews were counted.
        self._review(author_v.id, visible_package.id, rating=4, comment="visible")
        self._review(author_h.id, hidden_package.id, rating=5, comment="hidden", is_hidden=True)

        packages_router._reset_lifecycle_throttle()
        results = recommendations_router.get_top_rated_packages(limit=1, db=self.db)

        ids = [p.id for p in results]
        self.assertEqual(ids, [visible_package.id])
        self.assertNotIn(hidden_package.id, ids)


class TestHiddenReviewExcludedFromAgencyListings(_PostgresReviewTestCase):
    def test_agency_listing_excludes_hidden_reviews(self):
        agency = self._agency("AgencyListings")
        package = self._package("Listings", agency.id)
        admin = self._user("admin-listings@example.com", role=models.UserRole.ADMIN)
        visible_author = self._user("agency-visible@example.com")
        hidden_author = self._user("agency-hidden@example.com")

        visible = self._review(visible_author.id, package.id, rating=5, comment="visible")
        self._review(hidden_author.id, package.id, rating=1, comment="hidden", is_hidden=True)

        results = agencies_router.list_agency_reviews(
            agency_id=agency.id, db=self.db, user=admin
        )

        ids = [r.id for r in results]
        self.assertEqual(ids, [visible.id])


class TestReviewPersistenceAndRetrieval(_PostgresReviewTestCase):
    def test_created_review_persists_and_is_retrievable(self):
        agency = self._agency("AgencyPersistence")
        package = self._package("Persistence", agency.id)
        user = self._user("persistence@example.com")
        self._booking(user.id, package.id, models.BookingStatus.CONFIRMED.value)

        created = packages_router.create_review(
            package_id=package.id,
            body=schemas.ReviewCreate(package_id=package.id, rating=3, comment="persisted"),
            user=user,
            db=self.db,
        )
        review_id = created.id

        # Drop the identity map, then read it back from PostgreSQL.
        self.db.expire_all()
        reloaded = (
            self.db.query(models.Review).filter(models.Review.id == review_id).one()
        )
        self.assertEqual(reloaded.rating, 3)
        self.assertEqual(reloaded.comment, "persisted")
        self.assertEqual(reloaded.package_id, package.id)
        self.assertEqual(reloaded.user_id, user.id)
        self.assertFalse(reloaded.is_hidden)

        raw = self.connection.execute(
            text("SELECT comment FROM reviews WHERE id = :rid"), {"rid": review_id}
        ).scalar()
        self.assertEqual(raw, "persisted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
