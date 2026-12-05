"""Focused tests for SQL-aggregated agency stats and analytics (C4).

``get_agency_stats`` (``GET /agencies/{id}/stats``) and ``get_analytics``
(``GET /agencies/{id}/analytics``) used to load the full ``agency.packages``
relationship and every ``Booking`` ORM row, then aggregate in Python. They now:

  * count packages with ``COUNT(Package.id)`` (``_agency_package_count``),
  * aggregate bookings with a single JOIN + ``COUNT``/``SUM``/``CASE``/``GROUP BY``.

These tests verify exact parity against a local re-implementation of the previous
Python semantics (``legacy_stats`` / ``legacy_analytics``) across mixed statuses,
case variations, NULL status, offered/total price fallbacks and edge datasets, plus
a constant query count, the empty-package guard, and authorization/404 behaviour.

A real in-memory SQLite database is used (no production connection); queries are
counted with an engine ``before_cursor_execute`` listener.

Run with:
    backend/.venv/Scripts/python.exe tests/test_agency_stats_analytics_aggregation.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies  # noqa: E402

PASSWORD = "StrongPass1"

CONFIRMED = models.BookingStatus.CONFIRMED.value
COMPLETED = models.BookingStatus.COMPLETED.value
IN_PROGRESS = models.BookingStatus.IN_PROGRESS.value
CANCELLED = models.BookingStatus.CANCELLED.value

ANALYTICS_KEYS = {
    "total_packages",
    "bookings_total",
    "bookings_pending",
    "bookings_payment_pending",
    "bookings_confirmed",
    "bookings_in_progress",
    "bookings_completed",
    "revenue_total",
}


def legacy_stats(bookings, package_count):
    """Reference implementation of the previous Python stats aggregation."""
    total_revenue = sum(b["total_price"] for b in bookings if b["total_price"])
    active_bookings = len([b for b in bookings if b["status"] != CANCELLED])
    return {
        "total_packages": package_count,
        "active_bookings": active_bookings,
        "total_revenue": total_revenue,
    }


def legacy_analytics(bookings, package_count):
    """Reference implementation of the previous Python analytics aggregation."""
    counts = {s.value: 0 for s in models.BookingStatus}
    revenue_total = 0.0
    for b in bookings:
        status_val = (b["status"] or "").lower()
        counts[status_val] = counts.get(status_val, 0) + 1
        if status_val in (CONFIRMED, COMPLETED, IN_PROGRESS):
            revenue_total += float(
                b["offered_total_price"]
                if b["offered_total_price"] is not None
                else (b["total_price"] or 0)
            )
    return {
        "total_packages": package_count,
        "bookings_total": len(bookings),
        "bookings_pending": counts.get(models.BookingStatus.PENDING.value, 0),
        "bookings_payment_pending": counts.get(models.BookingStatus.PAYMENT_PENDING.value, 0),
        "bookings_confirmed": counts.get(CONFIRMED, 0),
        "bookings_in_progress": counts.get(IN_PROGRESS, 0),
        "bookings_completed": counts.get(COMPLETED, 0),
        "revenue_total": revenue_total,
    }


class AgencyAggregationBase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = Session(bind=self.engine)
        self.addCleanup(self.db.close)
        self._seq = 0
        self._statements = []
        event.listen(self.engine, "before_cursor_execute", self._record)

    def _record(self, conn, cursor, statement, parameters, context, executemany):
        self._statements.append(statement)

    def count_selects(self, fn, *args, **kwargs):
        """Run ``fn`` and return ``(result, number_of_DML_statements)``."""
        self._statements = []
        result = fn(*args, **kwargs)
        relevant = [
            s for s in self._statements
            if s.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
        ]
        return result, len(relevant)

    def fresh_session(self):
        """A second session, mirroring the per-request session a real call uses."""
        session = Session(bind=self.engine)
        self.addCleanup(session.close)
        return session

    # -- seeding ---------------------------------------------------------------
    def seed_agency(self, name="Agency"):
        self._seq += 1
        agency = models.Agency(
            name=f"{name} {self._seq}",
            contact_email=f"a{self._seq}@example.com",
            status=models.AgencyStatus.ACTIVE.value,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def seed_user(self, email, role, agency_id=None):
        user = models.User(
            email=email,
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name="User",
            role=role,
            agency_id=agency_id,
            is_verified=True,
            is_email_verified=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def seed_package(self, agency_id, title="Package", price=100.0):
        package = models.Package(title=f"{title}-{self._seq}", description="d", price=price, agency_id=agency_id)
        self.db.add(package)
        self.db.commit()
        self.db.refresh(package)
        return package

    def seed_booking(self, package_id, status, *, total_price=None, offered_total_price=None):
        booking = models.Booking(
            package_id=package_id,
            status=status,
            total_price=total_price,
            offered_total_price=offered_total_price,
        )
        self.db.add(booking)
        self.db.commit()
        self.db.refresh(booking)
        return booking

    def seed_null_status_booking(self, package_id, *, total_price=None, offered_total_price=None):
        """Insert a booking whose ``status`` column is genuinely NULL.

        The ``status`` column carries a Python-side default, so ``None`` cannot be
        set through the ORM constructor; the value is forced with an UPDATE.
        """
        booking = self.seed_booking(package_id, "pending", total_price=total_price,
                                    offered_total_price=offered_total_price)
        self.db.execute(
            models.Booking.__table__.update()
            .where(models.Booking.__table__.c.id == booking.id)
            .values(status=None)
        )
        self.db.commit()
        self.db.refresh(booking)
        assert booking.status is None
        return booking

    def owner(self, agency_id):
        return self.seed_user(f"owner-{agency_id}@example.com", models.UserRole.AGENCY, agency_id=agency_id)


class StatsParityTests(AgencyAggregationBase):
    def _scenario(self):
        agency = self.seed_agency("Stats")
        package = self.seed_package(agency.id)
        # (status, total_price, offered_total_price)
        rows = [
            ("confirmed", 250.0, None),
            ("cancelled", 100.0, None),           # excluded from active, included in revenue
            (None, 50.0, None),                   # NULL status -> active
            ("Cancelled", 75.0, None),            # case variation -> active
            ("pending", 0.0, None),               # zero is sum-neutral
            ("pending", None, None),              # NULL price ignored
            ("confirmed", -20.0, None),           # negative retained
            ("weird_status", 10.0, None),         # unknown status -> active
        ]
        for status, total, offered in rows:
            if status is None:
                self.seed_null_status_booking(package.id, total_price=total)
            else:
                self.seed_booking(package.id, status, total_price=total, offered_total_price=offered)
        return agency, [{"status": s, "total_price": t, "offered_total_price": o} for s, t, o in rows], 1

    def test_mixed_and_edge_cases_match_legacy(self):
        agency, bookings, package_count = self._scenario()
        stats = agencies.get_agency_stats(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(dict(stats), legacy_stats(bookings, package_count))

    def test_zero_bookings_revenue_is_numeric_zero(self):
        agency = self.seed_agency("Empty")
        self.seed_package(agency.id)
        stats = agencies.get_agency_stats(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(stats["total_packages"], 1)
        self.assertEqual(stats["active_bookings"], 0)
        self.assertEqual(float(stats["total_revenue"]), 0.0)

    def test_zero_packages(self):
        agency = self.seed_agency("NoPkg")
        stats = agencies.get_agency_stats(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(stats, {"total_packages": 0, "active_bookings": 0, "total_revenue": 0.0})

    def test_multiple_packages_and_scoping(self):
        agency = self.seed_agency("Multi")
        p1 = self.seed_package(agency.id)
        p2 = self.seed_package(agency.id)
        p3 = self.seed_package(agency.id)
        self.seed_booking(p1.id, "confirmed", total_price=100.0)
        self.seed_booking(p2.id, "cancelled", total_price=200.0)
        self.seed_booking(p3.id, "completed", total_price=300.0)

        other = self.seed_agency("Other")
        other_pkg = self.seed_package(other.id)
        self.seed_booking(other_pkg.id, "confirmed", total_price=9999.0)

        stats = agencies.get_agency_stats(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(stats["total_packages"], 3)
        self.assertEqual(stats["active_bookings"], 2)  # confirmed + completed, cancelled excluded
        self.assertEqual(stats["total_revenue"], 600.0)  # 9999 excluded (other agency)

    def test_query_count_constant(self):
        agency = self.seed_agency("Count")
        package = self.seed_package(agency.id)
        owner = self.owner(agency.id)
        counts = []
        for target in (1, 10, 50):
            while self.db.query(models.Booking).count() < target:
                self.seed_booking(package.id, "confirmed", total_price=10.0)
            db = self.fresh_session()
            user = db.get(models.User, owner.id)
            _, n = self.count_selects(agencies.get_agency_stats, agency.id, db=db, user=user)
            counts.append(n)
        self.assertEqual(counts, [3, 3, 3])


class AnalyticsParityTests(AgencyAggregationBase):
    def _scenario(self):
        agency = self.seed_agency("Analytics")
        package = self.seed_package(agency.id)
        # (status, total_price, offered_total_price)
        rows = [
            ("confirmed", 100.0, 120.0),          # offered wins
            ("confirmed", 140.0, None),           # fallback to total
            ("confirmed", 999.0, 0.0),            # offered zero must NOT fall back
            ("confirmed", None, None),            # both NULL -> 0
            ("completed", 200.0, None),
            ("IN_PROGRESS", 50.0, 55.0),          # case variation
            ("cancelled", 300.0, None),           # not revenue-bearing
            ("Cancelled", 10.0, None),            # case variation, not revenue-bearing
            (None, 40.0, None),                   # NULL status group ""
            ("pending", 5.0, None),
            ("payment_pending", 6.0, None),
            ("weird_status", 7.0, None),          # unknown status
            ("confirmed", -30.0, None),           # negative offered/total
        ]
        for status, total, offered in rows:
            if status is None:
                self.seed_null_status_booking(package.id, total_price=total, offered_total_price=offered)
            else:
                self.seed_booking(package.id, status, total_price=total, offered_total_price=offered)
        return agency, [{"status": s, "total_price": t, "offered_total_price": o} for s, t, o in rows], 1

    def test_mixed_and_edge_cases_match_legacy(self):
        agency, bookings, package_count = self._scenario()
        result = agencies.get_analytics(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(result.model_dump(), legacy_analytics(bookings, package_count))

    def test_offered_zero_does_not_fall_back(self):
        agency = self.seed_agency("ZeroOffered")
        package = self.seed_package(agency.id)
        self.seed_booking(package.id, "confirmed", total_price=999.0, offered_total_price=0.0)
        result = agencies.get_analytics(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(result.revenue_total, 0.0)

    def test_offered_none_falls_back_to_total(self):
        agency = self.seed_agency("Fallback")
        package = self.seed_package(agency.id)
        self.seed_booking(package.id, "completed", total_price=140.0, offered_total_price=None)
        result = agencies.get_analytics(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(result.revenue_total, 140.0)

    def test_both_prices_null(self):
        agency = self.seed_agency("BothNull")
        package = self.seed_package(agency.id)
        self.seed_booking(package.id, "in_progress", total_price=None, offered_total_price=None)
        result = agencies.get_analytics(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(result.revenue_total, 0.0)

    def test_unknown_status_contributes_to_total_but_not_keys(self):
        agency = self.seed_agency("Unknown")
        package = self.seed_package(agency.id)
        self.seed_booking(package.id, "pending", total_price=1.0)
        self.seed_booking(package.id, "weird_status", total_price=1.0)
        result = agencies.get_analytics(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(result.bookings_total, 2)
        self.assertEqual(result.bookings_pending, 1)
        self.assertEqual(set(result.model_dump().keys()), ANALYTICS_KEYS)

    def test_zero_bookings(self):
        agency = self.seed_agency("NoBookings")
        self.seed_package(agency.id)
        result = agencies.get_analytics(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(result.bookings_total, 0)
        self.assertEqual(result.total_packages, 1)
        self.assertEqual(result.revenue_total, 0.0)

    def test_zero_packages(self):
        agency = self.seed_agency("NoPkg")
        result = agencies.get_analytics(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(result.model_dump(), legacy_analytics([], 0))

    def test_multiple_packages_and_scoping(self):
        agency = self.seed_agency("Multi")
        p1 = self.seed_package(agency.id)
        p2 = self.seed_package(agency.id)
        self.seed_booking(p1.id, "confirmed", total_price=100.0, offered_total_price=110.0)
        self.seed_booking(p2.id, "completed", total_price=200.0)

        other = self.seed_agency("Other")
        other_pkg = self.seed_package(other.id)
        self.seed_booking(other_pkg.id, "confirmed", total_price=9999.0)

        result = agencies.get_analytics(agency.id, db=self.db, user=self.owner(agency.id))
        self.assertEqual(result.total_packages, 2)
        self.assertEqual(result.bookings_total, 2)
        self.assertEqual(result.revenue_total, 310.0)  # 110 + 200, 9999 excluded

    def test_query_count_constant_with_packages(self):
        agency = self.seed_agency("Count")
        package = self.seed_package(agency.id)
        owner = self.owner(agency.id)
        counts = []
        for target in (1, 10, 50):
            while self.db.query(models.Booking).count() < target:
                self.seed_booking(package.id, "confirmed", total_price=10.0, offered_total_price=12.0)
            db = self.fresh_session()
            user = db.get(models.User, owner.id)
            _, n = self.count_selects(agencies.get_analytics, agency.id, db=db, user=user)
            counts.append(n)
        self.assertEqual(counts, [3, 3, 3])

    def test_query_count_without_packages(self):
        agency = self.seed_agency("NoPkgCount")
        owner = self.owner(agency.id)
        db = self.fresh_session()
        user = db.get(models.User, owner.id)
        _, n = self.count_selects(agencies.get_analytics, agency.id, db=db, user=user)
        # Agency lookup + package COUNT only; the Booking aggregate is skipped.
        self.assertEqual(n, 2)


class AuthorizationTests(AgencyAggregationBase):
    def setUp(self):
        super().setUp()
        self.agency = self.seed_agency("Owner")
        self.package = self.seed_package(self.agency.id)
        self.seed_booking(self.package.id, "confirmed", total_price=100.0)

    def test_owner_and_admin_allowed_on_both_endpoints(self):
        owner = self.owner(self.agency.id)
        admin = self.seed_user("admin@example.com", models.UserRole.ADMIN)
        for user in (owner, admin):
            self.assertIn("total_revenue", agencies.get_agency_stats(self.agency.id, db=self.db, user=user))
            self.assertEqual(
                agencies.get_analytics(self.agency.id, db=self.db, user=user).bookings_total, 1
            )

    def test_customer_forbidden_on_both_endpoints(self):
        customer = self.seed_user("buyer@example.com", models.UserRole.USER)
        for fn in (agencies.get_agency_stats, agencies.get_analytics):
            with self.assertRaises(HTTPException) as ctx:
                fn(self.agency.id, db=self.db, user=customer)
            self.assertEqual(ctx.exception.status_code, 403)

    def test_other_agency_forbidden_on_both_endpoints(self):
        other = self.seed_agency("Other")
        intruder = self.owner(other.id)
        for fn in (agencies.get_agency_stats, agencies.get_analytics):
            with self.assertRaises(HTTPException) as ctx:
                fn(self.agency.id, db=self.db, user=intruder)
            self.assertEqual(ctx.exception.status_code, 403)

    def test_missing_agency_returns_404_on_both_endpoints(self):
        admin = self.seed_user("admin2@example.com", models.UserRole.ADMIN)
        for fn in (agencies.get_agency_stats, agencies.get_analytics):
            with self.assertRaises(HTTPException) as ctx:
                fn(99999, db=self.db, user=admin)
            self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
