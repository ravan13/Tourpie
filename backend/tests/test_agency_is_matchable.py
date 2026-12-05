"""Focused tests for ``trip_marketplace._agency_is_matchable``.

The helper decides whether an agency may be matched to custom trip requests. It
must follow the canonical agency status model introduced in Step 1: only a
normalized status of ``active`` counts, combined with an explicitly enabled
``custom_trip_requests_enabled`` flag. The legacy ``approved`` synonym, every
other status, a missing agency and a disabled/unknown flag must all be rejected.

No database is used: the router is imported in-process and agencies are plain
attribute objects, so nothing connects to a database.

Run with:
    backend/.venv/Scripts/python.exe tests/test_agency_is_matchable.py
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models  # noqa: E402
from app.routers import trip_marketplace as tm  # noqa: E402


def make_agency(**overrides):
    data = {
        "id": 1,
        "status": "active",
        "custom_trip_requests_enabled": True,
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


class MatchableAgencyTests(unittest.TestCase):
    def test_active_string_and_enabled_is_matchable(self):
        self.assertTrue(tm._agency_is_matchable(make_agency(status="active")))

    def test_active_enum_and_enabled_is_matchable(self):
        self.assertTrue(tm._agency_is_matchable(make_agency(status=models.AgencyStatus.ACTIVE)))

    def test_normalization_is_case_and_whitespace_insensitive(self):
        for value in ("ACTIVE", "Active", "  active  "):
            with self.subTest(status=value):
                self.assertTrue(tm._agency_is_matchable(make_agency(status=value)))


class NotMatchableTests(unittest.TestCase):
    def assert_not_matchable(self, agency):
        self.assertFalse(tm._agency_is_matchable(agency))

    def test_enabled_flag_false_is_not_matchable(self):
        self.assert_not_matchable(make_agency(custom_trip_requests_enabled=False))

    def test_enabled_flag_none_is_not_matchable(self):
        self.assert_not_matchable(make_agency(custom_trip_requests_enabled=None))

    def test_missing_enabled_flag_is_not_matchable(self):
        agency = make_agency()
        del agency.custom_trip_requests_enabled
        self.assert_not_matchable(agency)

    def test_non_active_statuses_are_not_matchable(self):
        for value in ("pending", "rejected", "suspended", "deleted"):
            with self.subTest(status=value):
                self.assert_not_matchable(make_agency(status=value))

    def test_legacy_approved_is_not_matchable(self):
        self.assert_not_matchable(make_agency(status="approved"))

    def test_enum_non_active_statuses_are_not_matchable(self):
        for value in (
            models.AgencyStatus.PENDING,
            models.AgencyStatus.REJECTED,
            models.AgencyStatus.SUSPENDED,
            models.AgencyStatus.DELETED,
        ):
            with self.subTest(status=value):
                self.assert_not_matchable(make_agency(status=value))

    def test_null_and_empty_status_are_not_matchable(self):
        for value in (None, "", "   "):
            with self.subTest(status=value):
                self.assert_not_matchable(make_agency(status=value))

    def test_missing_status_attribute_is_not_matchable(self):
        agency = make_agency()
        del agency.status
        self.assert_not_matchable(agency)

    def test_missing_agency_is_not_matchable(self):
        self.assert_not_matchable(None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
