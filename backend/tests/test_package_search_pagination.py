"""Verify optional pagination in ``search_packages`` (F8 P3).

``search_packages`` gained optional ``skip`` / ``limit`` query parameters.
Pagination is applied in Python, *after* every SQL filter, the Python price and
date filters, and every sorting mode (``cheapest`` / ``best_value`` /
``popular``), by slicing the final sorted list. No SQL ``LIMIT`` / ``OFFSET`` is
introduced, so the existing filter/sort semantics stay byte-for-byte identical
and the five frontend callers keep receiving the complete result set when the
parameters are omitted.

The tests use a disposable in-memory SQLite database and a
``before_cursor_execute`` statement counter — never a production or external
database.

Run with:
    backend/.venv/Scripts/python.exe tests/test_package_search_pagination.py
"""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import packages as packages_router  # noqa: E402


class _StatementCounter:
    """Counts SQL statements emitted through an engine."""

    def __init__(self, engine):
        self.records = []
        self._engine = engine
        self._handler = self._record
        event.listen(engine, "before_cursor_execute", self._handler)

    def _record(self, conn, cursor, statement, parameters, context, executemany):
        self.records.append((statement, parameters))

    def reset(self):
        self.records.clear()

    def count(self):
        return len(self.records)

    def matching(self, fragment):
        return [s for s, _ in self.records if fragment in s]

    def close(self):
        event.remove(self._engine, "before_cursor_execute", self._handler)


# 2 lifecycle scans + 1 main SELECT (the NULL back-fills moved to a migration).
FIXED_QUERIES = 3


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
        # Public packages must belong to an active agency to be discoverable.
        self.agency = self._agency("Public")

    def tearDown(self):
        self.counter.close()
        self.db.close()
        self.engine.dispose()

    # --- helpers ---------------------------------------------------------
    def _agency(self, name):
        agency = models.Agency(
            name=name,
            description=f"{name} description",
            contact_email=f"{name.lower()}@example.com",
            status="active",
        )
        self.db.add(agency)
        return agency

    def _package(
        self,
        title,
        price=100.0,
        duration=2,
        start_date=None,
        end_date=None,
        agency=None,
    ):
        if agency is None:
            agency = self.agency
        pkg = models.Package(
            title=title,
            description="d",
            price=price,
            status="active",
            destination="Baku",
            duration_days=duration,
            capacity=2,
            agency=agency,
            start_date=start_date,
            end_date=end_date,
        )
        self.db.add(pkg)
        return pkg

    def _review(self, package_id, amount):
        # Distinct reviewers: the unique index uq_reviews_user_package forbids
        # two reviews by the same user on the same package.
        for index in range(amount):
            self.db.add(
                models.Review(package_id=package_id, user_id=1000 + index, rating=5, comment="ok")
            )

    def _finalize(self):
        self.db.commit()
        self.db.expunge_all()

    def _search(self, **kwargs):
        self.counter.reset()
        # Force the lifecycle pass to run on every call so the fixed query count
        # stays valid under the C7 Stage 2 process-local throttle.
        packages_router._reset_lifecycle_throttle()
        items = packages_router.search_packages(db=self.db, **kwargs)
        return items, self.counter.count()

    def _price_series(self, n=5):
        """P0..P(n-1) with ascending price and equal duration (best_value
        order == cheapest order == ascending price)."""
        return [self._package(f"P{i}", price=float((i + 1) * 10)) for i in range(n)]

    def _count_query_placeholders(self):
        """Number of bound values in the batched popular review-count query."""
        for statement, parameters in self.counter.records:
            low = statement.lower()
            if "count(" in low and "group by" in low:
                n = statement.count("?")
                if n == 0 and isinstance(parameters, (tuple, list)):
                    n = len(parameters)
                return n
        return None


class OmittedParametersTests(_Base):
    def test_omitted_parameters_return_full_result(self):
        self._price_series(5)
        self._finalize()

        items, _ = self._search()

        self.assertEqual([p.title for p in items], ["P0", "P1", "P2", "P3", "P4"])

    def test_explicit_none_matches_omitted(self):
        self._price_series(5)
        self._finalize()

        omitted, _ = self._search()
        explicit, _ = self._search(skip=None, limit=None)

        self.assertEqual([p.id for p in omitted], [p.id for p in explicit])


class PaginationTests(_Base):
    def test_limit_only(self):
        self._price_series(5)
        self._finalize()

        items, _ = self._search(limit=2)

        self.assertEqual([p.title for p in items], ["P0", "P1"])

    def test_skip_only(self):
        self._price_series(5)
        self._finalize()

        items, _ = self._search(skip=3)

        self.assertEqual([p.title for p in items], ["P3", "P4"])

    def test_skip_and_limit(self):
        self._price_series(5)
        self._finalize()

        items, _ = self._search(skip=1, limit=2)

        self.assertEqual([p.title for p in items], ["P1", "P2"])

    def test_skip_beyond_result_length(self):
        self._price_series(5)
        self._finalize()

        items, _ = self._search(skip=100, limit=10)

        self.assertEqual(items, [])

    def test_limit_zero_returns_empty(self):
        self._price_series(5)
        self._finalize()

        items, _ = self._search(limit=0)

        self.assertEqual(items, [])

    def test_negative_skip_and_limit_are_clamped(self):
        self._price_series(5)
        self._finalize()

        # skip < 0 -> 0, limit < 0 -> 0 => empty window.
        items, _ = self._search(skip=-5, limit=-3)
        self.assertEqual(items, [])

        # skip < 0 clamps to 0; no limit -> the whole set.
        items, _ = self._search(skip=-5)
        self.assertEqual([p.title for p in items], ["P0", "P1", "P2", "P3", "P4"])


class SortThenPaginateTests(_Base):
    def test_pagination_after_cheapest_sorting(self):
        # Prices 30, 10, 20, 40 -> cheapest ascending: P1, P2, P0, P3.
        for i, price in enumerate([30.0, 10.0, 20.0, 40.0]):
            self._package(f"P{i}", price=price)
        self._finalize()

        items, _ = self._search(sort_by="cheapest", skip=1, limit=2)

        self.assertEqual([p.title for p in items], ["P2", "P0"])

    def test_pagination_after_best_value_sorting(self):
        # price/duration: P0=50, P1=40, P2=30, P3=20 -> ascending P3,P2,P1,P0.
        for title, price, duration in [
            ("P0", 100.0, 2),
            ("P1", 120.0, 3),
            ("P2", 60.0, 2),
            ("P3", 20.0, 1),
        ]:
            self._package(title, price=price, duration=duration)
        self._finalize()

        items, _ = self._search(sort_by="best_value", skip=1, limit=2)

        self.assertEqual([p.title for p in items], ["P2", "P1"])

    def test_pagination_after_popular_sorting(self):
        p0 = self._package("P0", price=10.0)
        p1 = self._package("P1", price=20.0)
        p2 = self._package("P2", price=30.0)
        self.db.flush()
        self._review(p0.id, 1)
        self._review(p1.id, 3)
        self._review(p2.id, 2)
        self._finalize()

        items, _ = self._search(sort_by="popular", limit=2)

        self.assertEqual([p.title for p in items], ["P1", "P2"])


class FilterThenPaginateTests(_Base):
    def test_combined_price_and_date_filters_before_pagination(self):
        # P5 (price 35) is inside the budget but outside the travel window, so
        # the date filter must drop it *before* the slice is taken.
        for i, price in enumerate([10.0, 20.0, 30.0, 40.0, 50.0]):
            self._package(f"P{i}", price=price, end_date=datetime.date(2027, 6, 30))
        self._package("P5", price=35.0, end_date=datetime.date(2027, 5, 30))
        self._finalize()

        items, _ = self._search(
            min_budget=25,
            max_budget=45,
            people=1,
            depart_date="2027-06-15",
            sort_by="cheapest",
        )

        # Budget keeps P2(30), P3(40), P5(35); the date filter drops P5.
        self.assertEqual([p.title for p in items], ["P2", "P3"])

        paged, _ = self._search(
            min_budget=25,
            max_budget=45,
            people=1,
            depart_date="2027-06-15",
            sort_by="cheapest",
            limit=1,
        )
        self.assertEqual([p.title for p in paged], ["P2"])


class PopularCandidateCoverageTests(_Base):
    def test_count_query_covers_all_candidates_not_just_the_page(self):
        pkgs = self._price_series(5)
        self.db.flush()
        for idx, pkg in enumerate(pkgs):
            self._review(pkg.id, idx + 1)
        self._finalize()

        items, _ = self._search(sort_by="popular", limit=2)

        # Only two rows returned ...
        self.assertEqual(len(items), 2)
        # ... but popularity was counted over all five candidates.
        self.assertEqual(self._count_query_placeholders(), 5)


class ResponseAndQueryCountTests(_Base):
    def test_response_remains_a_bare_array(self):
        agency = self._agency("Alpha")
        for i in range(3):
            self._package(f"P{i}", price=float((i + 1) * 10), agency=agency)
        self._finalize()

        items, _ = self._search(limit=2)

        self.assertIsInstance(items, list)
        self.assertNotIsInstance(items, dict)
        payload = schemas.Package.model_validate(items[0])
        self.assertEqual(set(payload.model_dump().keys()), set(schemas.Package.model_fields))

    def test_pagination_does_not_change_query_count(self):
        self._price_series(10)
        self._finalize()

        _, unpaginated = self._search()
        _, paginated = self._search(skip=2, limit=3)

        self.assertEqual(unpaginated, FIXED_QUERIES)
        self.assertEqual(paginated, FIXED_QUERIES)
        # No SQL LIMIT/OFFSET is introduced by pagination.
        self.assertEqual(self.counter.matching("LIMIT"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
