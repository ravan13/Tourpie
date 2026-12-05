"""Focused tests for batched custom-trip-request agency matching.

``_match_request_to_agencies`` previously issued one ``Package`` lookup and one
``AgencyAvailability`` lookup per agency (roughly two queries per agency). It now
runs a single batched query for packages and a single batched query for
availability, grouped by ``agency_id`` in Python. These tests verify that:

  * multiple agencies with different package/availability combinations are
    classified exactly as before,
  * in-memory destination matching is preserved (declared coverage vs. package
    cover),
  * agencies with no matching packages are excluded,
  * agencies with no availability records are included,
  * blocked availability in the requested range excludes an agency,
  * the response order matches the agency query order,
  * the query count stays constant (does not grow per agency).

No database is used: ``db`` is a scripted fake and the router is imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_trip_request_agency_matching.py
"""

import datetime
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.routers import trip_marketplace as tm  # noqa: E402


START = datetime.date(2026, 3, 1)
END = datetime.date(2026, 3, 8)


class FakeResult:
    """Chainable query stub; ``all()``/``first()``/``scalar()`` unwrap the script."""

    def __init__(self, result):
        self._result = result

    def filter(self, *args, **kwargs):
        return self

    def distinct(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def group_by(self, *args, **kwargs):
        return self

    def all(self):
        return self._result

    def first(self):
        return self._result[0] if self._result else None

    def scalar(self):
        return self._result


class FakeDb:
    """Scripted session that counts ``query()`` calls.

    Results are returned in the order the queries are issued. An exhausted queue
    yields an empty result set.
    """

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        return FakeResult(self._results.pop(0) if self._results else [])


def make_request(**overrides):
    data = {
        "id": 101,
        "request_code": "TR-101",
        "country": "Japan",
        "city": "",
        "destination": "",
        "start_date": START,
        "end_date": END,
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


def make_agency(aid, **overrides):
    data = {
        "id": aid,
        "status": "active",
        "custom_trip_requests_enabled": True,
        "countries_served": ["Japan"],
        "cities_served": [],
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


def ids(agencies):
    return [a.id for a in agencies]


class MatchingBehaviorTests(unittest.TestCase):
    def test_mixed_package_and_availability_outcomes(self):
        a1 = make_agency(1, countries_served=["Japan"])          # in-memory match
        a2 = make_agency(2, countries_served=["France"])         # needs package, covered
        a3 = make_agency(3, countries_served=["Spain"])          # needs package, not covered
        a4 = make_agency(4, countries_served=[], cities_served=[])  # no coverage => match
        a5 = make_agency(5, status="pending")                    # not active
        a6 = make_agency(6, custom_trip_requests_enabled=False)  # not enabled

        # Query order: agencies, package cover, availability.
        db = FakeDb([[a1, a2, a3, a4, a5, a6], [(2,)], []])

        result = tm._match_request_to_agencies(db, make_request(country="Japan"))

        self.assertEqual(ids(result), [1, 2, 4])
        self.assertIs(result[0], a1)
        self.assertEqual(db.query_calls, 3)

    def test_agency_without_matching_packages_is_excluded(self):
        a1 = make_agency(1, countries_served=["France"])  # mismatch -> needs package
        db = FakeDb([[a1], []])  # no package cover returned

        result = tm._match_request_to_agencies(db, make_request(country="Japan"))

        self.assertEqual(result, [])
        # Availability query is skipped because nothing is eligible.
        self.assertEqual(db.query_calls, 2)

    def test_agency_without_availability_is_included(self):
        a1 = make_agency(1, countries_served=[])  # no declared coverage -> no package query
        db = FakeDb([[a1], []])  # empty availability result

        result = tm._match_request_to_agencies(db, make_request())

        self.assertEqual(ids(result), [1])
        # agencies + availability only (no package lookup needed).
        self.assertEqual(db.query_calls, 2)

    def test_blocked_availability_excludes_agency(self):
        a1 = make_agency(1, countries_served=[])
        db = FakeDb([[a1], [(1,)]])  # agency has a blocked date in range

        result = tm._match_request_to_agencies(db, make_request())

        self.assertEqual(result, [])
        self.assertEqual(db.query_calls, 2)

    def test_no_dates_skips_availability_query(self):
        a1 = make_agency(1, countries_served=["Japan"])
        db = FakeDb([[a1]])

        result = tm._match_request_to_agencies(
            db, make_request(country="Japan", start_date=None, end_date=None)
        )

        self.assertEqual(ids(result), [1])
        self.assertEqual(db.query_calls, 1)

    def test_no_location_information_yields_no_package_cover(self):
        # Declared coverage but no country/city/destination on the request: the
        # batched predicate matches nothing, so the agency is excluded exactly as
        # the previous per-agency implementation did.
        a1 = make_agency(1, countries_served=["Japan"])
        db = FakeDb([[a1], []])  # package query returns no rows

        result = tm._match_request_to_agencies(
            db, make_request(country="", city="", destination="")
        )

        self.assertEqual(result, [])
        self.assertEqual(db.query_calls, 2)

    def test_city_coverage_matches_in_memory(self):
        a1 = make_agency(1, countries_served=[], cities_served=["Kyoto"])
        db = FakeDb([[a1], []])  # agencies + availability (no package query)

        result = tm._match_request_to_agencies(db, make_request(country="", city="Kyoto"))

        self.assertEqual(ids(result), [1])
        self.assertEqual(db.query_calls, 2)

    def test_legacy_approved_status_is_not_matchable(self):
        # Migration 0007 normalizes the legacy 'approved' synonym to 'active'; an
        # unconverted row must never be matched.
        a1 = make_agency(1, status="approved", countries_served=[])
        db = FakeDb([[a1], []])  # agencies only; nothing eligible -> no more queries

        result = tm._match_request_to_agencies(db, make_request())

        self.assertEqual(result, [])
        self.assertEqual(db.query_calls, 1)

    def test_empty_agency_list(self):
        db = FakeDb([[]])

        result = tm._match_request_to_agencies(db, make_request())

        self.assertEqual(result, [])
        self.assertEqual(db.query_calls, 1)


class QueryCountTests(unittest.TestCase):
    def test_query_count_is_constant(self):
        def match_and_count(n):
            agencies = [make_agency(i + 1, countries_served=["France"]) for i in range(n)]
            cover = [(i + 1,) for i in range(n)]
            db = FakeDb([agencies, cover, []])
            result = tm._match_request_to_agencies(db, make_request(country="Japan"))
            self.assertEqual(len(result), n)
            return db.query_calls

        one = match_and_count(1)
        five = match_and_count(5)
        fifty = match_and_count(50)

        self.assertEqual(one, five)
        self.assertEqual(one, fifty)
        # Constant 3 queries, far below the previous per-agency cost (2 * n).
        self.assertEqual(one, 3)
        self.assertLess(fifty, 2 * 50)

    def test_destination_matches_need_no_package_query(self):
        def match_and_count(n):
            agencies = [make_agency(i + 1, countries_served=["Japan"]) for i in range(n)]
            db = FakeDb([agencies, []])  # agencies + availability only
            result = tm._match_request_to_agencies(db, make_request(country="Japan"))
            self.assertEqual(len(result), n)
            return db.query_calls

        self.assertEqual(match_and_count(1), 2)
        self.assertEqual(match_and_count(50), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
