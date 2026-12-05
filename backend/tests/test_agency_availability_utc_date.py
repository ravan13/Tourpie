"""Tests for the UTC-derived default window in agency availability listing.

``GET /agencies/{agency_id}/availability`` derives its default date window from
the UTC calendar date (``packages._today_utc``) rather than the server's local
date, so the window stays consistent with the package lifecycle logic around
midnight on non-UTC hosts.

Run with:
    backend/.venv/Scripts/python.exe tests/test_agency_availability_utc_date.py
"""

import datetime
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import agencies, packages  # noqa: E402


UTC = datetime.timezone.utc
FIXED_TODAY = datetime.date(2026, 3, 1)
AGENCY_ID = 7
# Offsets seeded for AGENCY_ID; the default window is FIXED_TODAY..+60 days.
SEEDED_OFFSETS = (-1, 0, 1, 10, 11, 12, 60, 61)


def _agency_user(agency_id: int = AGENCY_ID) -> models.User:
    return models.User(
        email="agency@example.com",
        hashed_password="x",
        role=models.UserRole.AGENCY,
        agency_id=agency_id,
    )


class AvailabilityWindowTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)

        db = self.Session()
        # The endpoint now requires the caller's agency to be `active`, so the
        # referenced agency row must exist with the canonical active status.
        db.add(
            models.Agency(
                id=AGENCY_ID,
                name="Availability Agency",
                contact_email="agency@example.com",
                status=models.AgencyStatus.ACTIVE.value,
            )
        )
        for offset in SEEDED_OFFSETS:
            db.add(
                models.AgencyAvailability(
                    agency_id=AGENCY_ID,
                    date=FIXED_TODAY + datetime.timedelta(days=offset),
                )
            )
        db.commit()
        db.close()

    def tearDown(self):
        self.engine.dispose()

    def _query(self, *, start, end):
        db = self.Session()
        try:
            rows = agencies.list_availability(
                agency_id=AGENCY_ID,
                start=start,
                end=end,
                db=db,
                user=_agency_user(),
            )
            return [row.date for row in rows]
        finally:
            db.close()

    def _list_with_today(self, *, today, start=None, end=None):
        """Invoke the endpoint with a fixed ``_today_utc`` value."""
        with patch.object(agencies, "_today_utc", return_value=today):
            return self._query(start=start, end=end)

    def _list_at_instant(self, *, instant, start=None, end=None):
        """Invoke the endpoint at a fixed UTC instant (real helper chain)."""
        with patch.object(packages, "_now_utc", return_value=instant):
            return self._query(start=start, end=end)

    def test_explicit_start_and_end_are_used_verbatim(self):
        start = (FIXED_TODAY + datetime.timedelta(days=10)).isoformat()
        end = (FIXED_TODAY + datetime.timedelta(days=11)).isoformat()

        # A wildly different "today" must not influence an explicit window.
        dates = self._list_with_today(
            today=FIXED_TODAY + datetime.timedelta(days=100), start=start, end=end
        )

        self.assertEqual(
            dates,
            [
                FIXED_TODAY + datetime.timedelta(days=10),
                FIXED_TODAY + datetime.timedelta(days=11),
            ],
        )

    def test_default_start_is_the_utc_date(self):
        dates = self._list_with_today(today=FIXED_TODAY)

        self.assertTrue(dates)
        self.assertEqual(dates[0], FIXED_TODAY)
        # The day before the UTC date is outside the window.
        self.assertNotIn(FIXED_TODAY - datetime.timedelta(days=1), dates)

    def test_default_end_is_exactly_60_days_after_default_start(self):
        dates = self._list_with_today(today=FIXED_TODAY)

        self.assertEqual(dates[-1], FIXED_TODAY + datetime.timedelta(days=60))
        self.assertEqual((dates[-1] - dates[0]).days, 60)
        # One day past the window is excluded.
        self.assertNotIn(FIXED_TODAY + datetime.timedelta(days=61), dates)

    def test_boundary_instant_uses_utc_date_not_local_date(self):
        # 02:00 UTC on Mar 1: UTC has rolled to a new day, while a UTC-5 server
        # is still on Feb 28 (the date ``date.today()`` would have returned).
        instant = datetime.datetime(2026, 3, 1, 2, 0, tzinfo=UTC)
        local_date_utc_minus_5 = datetime.date(2026, 2, 28)

        dates = self._list_at_instant(instant=instant)

        self.assertEqual(dates[0], datetime.date(2026, 3, 1))
        self.assertIn(datetime.date(2026, 3, 1), dates)
        self.assertNotIn(local_date_utc_minus_5, dates)
        self.assertEqual(dates[-1], datetime.date(2026, 3, 1) + datetime.timedelta(days=60))


class UtcDateBoundaryTests(unittest.TestCase):
    def test_today_utc_uses_utc_calendar_date_across_midnight(self):
        instant = datetime.datetime(2026, 3, 1, 2, 0, tzinfo=UTC)
        utc_minus_5 = datetime.timezone(datetime.timedelta(hours=-5))
        local_date = instant.astimezone(utc_minus_5).date()

        with patch.object(packages, "_now_utc", return_value=instant):
            today = packages._today_utc()

        self.assertEqual(today, datetime.date(2026, 3, 1))
        self.assertEqual(local_date, datetime.date(2026, 2, 28))
        self.assertNotEqual(today, local_date)

    def test_endpoint_reuses_the_shared_utc_date_helper(self):
        # The router imports the same helper object, proving it no longer relies
        # on the server-local ``date.today()``.
        self.assertIs(agencies._today_utc, packages._today_utc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
