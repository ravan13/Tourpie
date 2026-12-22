"""Verify the SQL-side user date filtering in ``search_packages`` (F8 P4).

``search_packages`` used to filter ``depart_date`` / ``return_date`` /
``flexible_days`` in Python *after* ``query.all()``. The predicates now run in
SQL (still using the ``_parse_date`` helper and the ``[0, 14]`` flex clamp), so
the DB only returns travel-window matches. This file proves the SQL predicates
reproduce the original Python semantics exactly, covering NULL dates, inclusive
boundaries, the flexible window, invalid input, and interaction with the price
filter, every sort mode, the popular review-count batching and skip/limit
pagination.

The tests use a disposable in-memory SQLite database and a
``before_cursor_execute`` statement counter — never a production or external
database. The reference implementation below mirrors the removed Python loop so
results can be compared for exact parity.

Run with:
    backend/.venv/Scripts/python.exe tests/test_package_search_date_filter_sql.py
"""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import packages as packages_router  # noqa: E402


class _StatementCounter:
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

    def count_query_placeholders(self):
        for statement, parameters in self.records:
            low = statement.lower()
            if "count(" in low and "group by" in low:
                n = statement.count("?")
                if n == 0 and isinstance(parameters, (tuple, list)):
                    n = len(parameters)
                return n
        return None

    def close(self):
        event.remove(self._engine, "before_cursor_execute", self._handler)


# 2 lifecycle scans + 1 main SELECT (the NULL back-fills moved to a migration).
FIXED_QUERIES = 3


def reference_filter(rows, today, depart, ret, flex):
    """Exact re-implementation of the removed Python base + date filtering.

    Mirrors the lifecycle-visible base window (``status == active`` and
    ``start_date <= today <= end_date`` with NULLs allowed) followed by the old
    depart/return loop. Order follows the incoming row order.
    """
    out = []
    for p in rows:
        if p.status != "active":
            continue
        if p.start_date is not None and p.start_date > today:
            continue
        if p.end_date is not None and p.end_date < today:
            continue

        start = p.start_date
        end = p.end_date
        if depart or ret:
            if depart:
                d = depart
                if flex:
                    d1 = d - datetime.timedelta(days=flex)
                    d2 = d + datetime.timedelta(days=flex)
                    if start and d2 < start:
                        continue
                    if end and d1 > end:
                        continue
                else:
                    if start and d < start:
                        continue
                    if end and d > end:
                        continue
            if ret:
                r = ret
                if start and r < start:
                    continue
                if end and r > end:
                    continue
        out.append(p)
    return out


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
        # Use the router's own "today" so the base visibility window matches.
        self.today = packages_router._today_utc()

    def tearDown(self):
        self.counter.close()
        self.db.close()
        self.engine.dispose()

    # --- helpers ---------------------------------------------------------
    def _day(self, offset):
        return self.today + datetime.timedelta(days=offset)

    def _iso(self, offset):
        return self._day(offset).isoformat()

    def _agency(self, name):
        agency = models.Agency(
            name=name,
            description=f"{name} description",
            contact_email=f"{name.lower()}@example.com",
            status="active",
        )
        self.db.add(agency)
        return agency

    def _package(self, title, start_off=None, end_off=None, price=100.0, duration=2):
        pkg = models.Package(
            title=title,
            description="d",
            price=price,
            status="active",
            destination="Baku",
            duration_days=duration,
            capacity=2,
            agency=self.agency,
            start_date=None if start_off is None else self._day(start_off),
            end_date=None if end_off is None else self._day(end_off),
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
        return packages_router.search_packages(db=self.db, **kwargs)

    def _all_rows(self):
        return self.db.query(models.Package).order_by(models.Package.id).all()

    def _titles(self, items):
        return [p.title for p in items]


class DatasetMixin:
    """Rows that all survive the base visibility window (start <= today <= end)."""

    def build_dataset(self):
        self._package("A", start_off=-10, end_off=10)
        self._package("B", start_off=None, end_off=20)
        self._package("C", start_off=-20, end_off=None)
        self._package("D", start_off=None, end_off=None)
        self._package("E", start_off=0, end_off=0)
        self._package("F", start_off=-30, end_off=5)
        self._package("G", start_off=-5, end_off=30)
        self._package("H", start_off=0, end_off=40)
        self._finalize()


class DepartOnlyTests(_Base, DatasetMixin):
    def test_depart_only_inside_window(self):
        self.build_dataset()
        items = self._search(depart_date=self._iso(15))
        # B (end +20), C (null end), D (both null), G (end +30), H (end +40).
        self.assertEqual(sorted(self._titles(items)), ["B", "C", "D", "G", "H"])

    def test_depart_only_parity(self):
        self.build_dataset()
        rows = self._all_rows()
        items = self._search(depart_date=self._iso(15))
        expected = reference_filter(rows, self.today, self._day(15), None, 0)
        self.assertEqual([p.id for p in items], [p.id for p in expected])


class ReturnOnlyTests(_Base, DatasetMixin):
    def test_return_only_inside_window(self):
        self.build_dataset()
        items = self._search(return_date=self._iso(-1))
        # start must be <= ret(-1): A(-10), B(null), C(-20), D(null), F(-30), G(-5).
        self.assertEqual(sorted(self._titles(items)), ["A", "B", "C", "D", "F", "G"])

    def test_return_only_parity(self):
        self.build_dataset()
        rows = self._all_rows()
        items = self._search(return_date=self._iso(-1))
        expected = reference_filter(rows, self.today, None, self._day(-1), 0)
        self.assertEqual([p.id for p in items], [p.id for p in expected])


class BothDatesTests(_Base, DatasetMixin):
    def test_both_dates_parity(self):
        self.build_dataset()
        rows = self._all_rows()
        items = self._search(depart_date=self._iso(5), return_date=self._iso(1))
        expected = reference_filter(rows, self.today, self._day(5), self._day(1), 0)
        self.assertEqual([p.id for p in items], [p.id for p in expected])


class FlexibleDaysTests(_Base, DatasetMixin):
    def test_flex_values_parity(self):
        self.build_dataset()
        rows = self._all_rows()
        for flex in (0, 1, 7, 14):
            items = self._search(depart_date=self._iso(10), flexible_days=flex)
            expected = reference_filter(rows, self.today, self._day(10), None, flex)
            self.assertEqual(
                [p.id for p in items],
                [p.id for p in expected],
                msg=f"flex={flex}",
            )

    def test_flex_window_boundaries(self):
        # start = today, end = today + 5.
        self._package("S", start_off=0, end_off=5)
        self._finalize()

        # depart + flex == start -> inclusive keep (start <= d2 equality).
        kept = self._search(depart_date=self._iso(-3), flexible_days=3)
        self.assertIn("S", self._titles(kept))

        # depart + flex == start - 1 -> start after d2 -> reject.
        rejected = self._search(depart_date=self._iso(-4), flexible_days=3)
        self.assertNotIn("S", self._titles(rejected))

        # depart - flex == end -> inclusive keep (end >= d1 equality).
        kept_end = self._search(depart_date=self._iso(8), flexible_days=3)
        self.assertIn("S", self._titles(kept_end))

        # depart - flex == end + 1 -> end before d1 -> reject.
        rejected_end = self._search(depart_date=self._iso(9), flexible_days=3)
        self.assertNotIn("S", self._titles(rejected_end))

    def test_flexible_days_must_not_affect_return_date(self):
        self._package("S", start_off=0, end_off=5)
        self._finalize()

        # return = end + 1 is outside the window regardless of flexible_days.
        items = self._search(return_date=self._iso(6), flexible_days=14)
        self.assertNotIn("S", self._titles(items))


class NullDateTests(_Base, DatasetMixin):
    def test_null_combinations_are_permissive(self):
        self.build_dataset()
        rows = self._all_rows()
        # depart far past the end of most rows: only NULL-end and wide rows stay.
        items = self._search(depart_date=self._iso(50))
        expected = reference_filter(rows, self.today, self._day(50), None, 0)
        self.assertEqual([p.id for p in items], [p.id for p in expected])
        # Explicitly: rows with a NULL end_date survive even a far depart date.
        for title in ("C", "D"):
            self.assertIn(title, self._titles(items))

    def test_nulls_unaffected_without_pressure(self):
        self.build_dataset()
        # depart == today keeps every row (NULLs skipped, others span today).
        self.assertEqual(len(self._search(depart_date=self._iso(0))), 8)


class BoundaryTests(_Base):
    def test_inclusive_equality_boundaries(self):
        # start = today, end = today + 5.
        self._package("S", start_off=0, end_off=5)
        self._finalize()

        # depart == start_date -> kept (start <= depart equality).
        self.assertIn("S", self._titles(self._search(depart_date=self._iso(0))))
        # depart == end_date -> kept (end >= depart equality).
        self.assertIn("S", self._titles(self._search(depart_date=self._iso(5))))
        # return == start_date -> kept.
        self.assertIn("S", self._titles(self._search(return_date=self._iso(0))))
        # return == end_date -> kept.
        self.assertIn("S", self._titles(self._search(return_date=self._iso(5))))

    def test_one_day_outside_boundaries(self):
        self._package("S", start_off=0, end_off=5)
        self._finalize()

        # depart one day before start -> reject.
        self.assertNotIn("S", self._titles(self._search(depart_date=self._iso(-1))))
        # depart one day after end -> reject.
        self.assertNotIn("S", self._titles(self._search(depart_date=self._iso(6))))
        # return one day before start -> reject.
        self.assertNotIn("S", self._titles(self._search(return_date=self._iso(-1))))
        # return one day after end -> reject.
        self.assertNotIn("S", self._titles(self._search(return_date=self._iso(6))))


class InvalidAndEmptyDateTests(_Base, DatasetMixin):
    def test_invalid_date_strings_add_no_predicate(self):
        self.build_dataset()
        baseline = self._search()
        for bad in ("not-a-date", "2026-13-40", "31/12/2027"):
            items = self._search(depart_date=bad)
            self.assertEqual(
                [p.id for p in items], [p.id for p in baseline], msg=bad
            )

    def test_empty_date_strings_add_no_predicate(self):
        self.build_dataset()
        baseline = self._search()
        items = self._search(depart_date="", return_date="")
        self.assertEqual([p.id for p in items], [p.id for p in baseline])


class OmittedParametersTests(_Base, DatasetMixin):
    def test_omitted_dates_match_baseline(self):
        self.build_dataset()
        rows = self._all_rows()
        items = self._search()
        expected = reference_filter(rows, self.today, None, None, 0)
        self.assertEqual([p.id for p in items], [p.id for p in expected])


class ParityMatrixTests(_Base, DatasetMixin):
    def test_full_parity_matrix(self):
        self.build_dataset()
        rows = self._all_rows()
        depart_offsets = [None, -10, 0, 5, 20]
        return_offsets = [None, -10, 0, 5, 20]
        flex_values = [None, 0, 1, 7, 14]

        for doff in depart_offsets:
            for roff in return_offsets:
                for flex in flex_values:
                    kwargs = {}
                    if doff is not None:
                        kwargs["depart_date"] = self._iso(doff)
                    if roff is not None:
                        kwargs["return_date"] = self._iso(roff)
                    if flex is not None:
                        kwargs["flexible_days"] = flex

                    items = self._search(**kwargs)

                    eff_flex = int(flex or 0)
                    eff_flex = max(0, min(14, eff_flex))
                    expected = reference_filter(
                        rows,
                        self.today,
                        None if doff is None else self._day(doff),
                        None if roff is None else self._day(roff),
                        eff_flex,
                    )
                    self.assertEqual(
                        [p.id for p in items],
                        [p.id for p in expected],
                        msg=f"depart={doff} return={roff} flex={flex}",
                    )


class InteractionTests(_Base):
    def test_combined_date_and_price_filters(self):
        # All share the same travel window; only price differs.
        self._package("P1", start_off=0, end_off=30, price=100.0)
        self._package("P2", start_off=0, end_off=30, price=500.0)
        self._package("P3", start_off=0, end_off=30, price=300.0)
        self._finalize()

        items = self._search(
            depart_date=self._iso(29), min_budget=150, max_budget=400, people=1
        )
        # Budget keeps P3 only (P1 too cheap, P2 too expensive); date passes.
        self.assertEqual(self._titles(items), ["P3"])

        # Now push the date filter to exclude P3 as well.
        none_left = self._search(
            depart_date=self._iso(31), min_budget=150, max_budget=400, people=1
        )
        self.assertEqual(none_left, [])

    def test_sorting_modes_with_date_filter(self):
        # Same window so the date filter keeps all four.
        for title, price, duration in [
            ("P0", 100.0, 2),
            ("P1", 120.0, 3),
            ("P2", 60.0, 2),
            ("P3", 20.0, 1),
        ]:
            self._package(title, start_off=0, end_off=30, price=price, duration=duration)
        self._finalize()

        cheapest = self._search(sort_by="cheapest", depart_date=self._iso(15))
        self.assertEqual(self._titles(cheapest), ["P3", "P2", "P0", "P1"])

        best_value = self._search(sort_by="best_value", depart_date=self._iso(15))
        self.assertEqual(self._titles(best_value), ["P3", "P2", "P1", "P0"])

    def test_popular_sorting_with_date_filter(self):
        p0 = self._package("P0", start_off=0, end_off=30)
        p1 = self._package("P1", start_off=0, end_off=30)
        p2 = self._package("P2", start_off=0, end_off=30)
        self.db.flush()
        self._review(p0.id, 1)
        self._review(p1.id, 3)
        self._review(p2.id, 2)
        self._finalize()

        items = self._search(sort_by="popular", depart_date=self._iso(15))
        self.assertEqual(self._titles(items), ["P1", "P2", "P0"])

    def test_skip_limit_with_date_filter(self):
        for i in range(6):
            self._package(f"P{i}", start_off=0, end_off=30, price=float((i + 1) * 10))
        self._finalize()

        full = self._search(depart_date=self._iso(15), sort_by="cheapest")
        self.assertEqual(self._titles(full), ["P0", "P1", "P2", "P3", "P4", "P5"])

        page = self._search(
            depart_date=self._iso(15), sort_by="cheapest", skip=1, limit=2
        )
        self.assertEqual(self._titles(page), ["P1", "P2"])


class QueryCharacteristicTests(_Base):
    def test_popular_count_query_uses_only_date_matched_ids(self):
        # Five candidates pass the base window; only two match the date filter.
        for i in range(5):
            self._package(f"P{i}", start_off=0, end_off=30)
        self._package("Wide", start_off=-100, end_off=100)
        self._finalize()

        rows = self._all_rows()
        matched = reference_filter(rows, self.today, self._day(15), None, 0)
        # P0..P4 (end +30 >= +15) plus Wide; every row matches here.
        items = self._search(sort_by="popular", depart_date=self._iso(15))
        self.assertEqual(self.counter.count_query_placeholders(), len(matched))
        self.assertEqual(len(items), len(matched))

        # Tight window that matches a strict subset (only Wide spans it).
        self._search(sort_by="popular", depart_date=self._iso(100))
        matched_tight = reference_filter(rows, self.today, self._day(100), None, 0)
        self.assertEqual(self._titles(self._search(sort_by="popular", depart_date=self._iso(100))), ["Wide"])
        self.assertEqual(
            self.counter.count_query_placeholders(), len(matched_tight)
        )
        self.assertLess(len(matched_tight), len(rows))

    def test_query_count_unchanged_with_date_filter(self):
        self._package("P0", start_off=0, end_off=30)
        self._finalize()
        self._search()
        baseline = self.counter.count()
        self._search(depart_date=self._iso(15))
        self.assertEqual(self.counter.count(), baseline)
        self.assertEqual(baseline, FIXED_QUERIES)


if __name__ == "__main__":
    unittest.main(verbosity=2)
