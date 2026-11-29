"""Focused tests for batched ``sort_by="popular"`` in ``search_packages`` (F8 P1).

``search_packages`` used to compute popularity with ``len(pkg.reviews)``, which
lazy-loaded the ``Package.reviews`` relationship once per package (an N+1). It
now issues a single grouped review-count query over the result package IDs and
sorts by the resulting counts.

Covered here:

  * popular ordering across several packages,
  * hidden reviews are still counted (no ``is_hidden`` predicate is added),
  * packages with no reviews score zero,
  * equal counts keep the original (stable) order,
  * the query count is constant for 1, 10 and 50 packages,
  * an empty result issues no review-count query,
  * the per-package ``reviews`` relationship is never touched,
  * other sorting modes are unaffected.

No database is used: ``db`` is a scripted fake and the router is imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_package_search_queries.py
"""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.dialects import postgresql  # noqa: E402
from app import models  # noqa: E402
from app.routers import packages as packages_router  # noqa: E402


class FakePackage:
    """Package stub whose ``reviews`` relationship access is forbidden.

    Accessing ``reviews`` raises, guaranteeing the code no longer lazy-loads the
    relationship when computing popularity.
    """

    def __init__(self, pid, duration_days=3, price=100.0):
        self.id = pid
        self.status = "active"
        self.start_date = None
        self.end_date = None
        self.duration_days = duration_days
        self.price = price
        self.base_currency = "USD"
        self.pricing_mode = "auto"
        self.prices = None
        self.images = None
        self.highlights = None
        self.created_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)

    @property
    def reviews(self):  # pragma: no cover - only trips on a regression
        raise AssertionError("per-package reviews relationship must not be accessed")


class FakeResult:
    """Chainable query stub recording filters and grouping."""

    def __init__(self, db, result):
        self._db = db
        self._result = result

    def join(self, *args, **kwargs):
        return self

    def options(self, *args, **kwargs):
        # Compatibility with ``joinedload`` options chained by the router (F8
        # P2). This is a no-op on the double only; eager loading is verified
        # against a real in-memory SQLite session in
        # ``test_package_agency_eager_loading.py``.
        return self

    def filter(self, *args, **kwargs):
        self._db.filter_args[-1].append(args)
        return self

    def order_by(self, *args, **kwargs):
        return self

    def group_by(self, *args, **kwargs):
        self._db.group_by_calls += 1
        return self

    def offset(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def all(self):
        return self._result if isinstance(self._result, list) else []

    def first(self):
        if isinstance(self._result, list) and self._result:
            return self._result[0]
        return None

    def scalar(self):
        return self._result

    def update(self, *args, **kwargs):
        return self._result if isinstance(self._result, int) else 0


class FakeDb:
    """Scripted session. Consumes one queued result per ``query()`` call."""

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0
        self.filter_args = []
        self.group_by_calls = 0
        self.commit_calls = 0
        self.flush_calls = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        self.filter_args.append([])
        return FakeResult(self, self._results.pop(0) if self._results else [])

    def commit(self):
        self.commit_calls += 1

    def flush(self):
        self.flush_calls += 1


def build_db(packages, counts=()):
    """Queue the two lifecycle scans, the main scan, and (only when there are
    results) the batched review-count query.

    The three NULL back-fills that used to run in the request path now live in
    the ``0005_package_null_backfills`` migration, so no UPDATE is queued.
    """
    results = [[], [], packages]
    if packages:
        results.append(list(counts))
    return FakeDb(results)


def compiled_filters(db, query_index):
    parts = []
    for args in db.filter_args[query_index]:
        parts.extend(
            str(arg.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            for arg in args
        )
    return " ".join(parts)


def search(db, sort_by):
    # Force the lifecycle pass to run so its two scans consume the queued fake
    # results under the C7 Stage 2 process-local throttle.
    packages_router._reset_lifecycle_throttle()
    return packages_router.search_packages(sort_by=sort_by, db=db)


class PopularOrderingTests(unittest.TestCase):
    def test_orders_by_review_count_descending(self):
        pkgs = [FakePackage(1), FakePackage(2), FakePackage(3), FakePackage(4)]
        db = build_db(pkgs, [(1, 1), (2, 5), (3, 0), (4, 3)])

        out = search(db, "popular")

        self.assertEqual([p.id for p in out], [2, 4, 1, 3])

    def test_packages_without_reviews_score_zero(self):
        pkgs = [FakePackage(1), FakePackage(2), FakePackage(3)]
        # Package 3 has no row in the grouped result -> count 0.
        db = build_db(pkgs, [(1, 2), (2, 4)])

        out = search(db, "popular")

        self.assertEqual([p.id for p in out], [2, 1, 3])

    def test_equal_counts_preserve_original_order(self):
        pkgs = [FakePackage(9), FakePackage(8), FakePackage(7)]
        db = build_db(pkgs, [(9, 3), (8, 3), (7, 3)])

        out = search(db, "popular")

        # Stable sort with equal keys keeps the incoming order.
        self.assertEqual([p.id for p in out], [9, 8, 7])


class CountSemanticsTests(unittest.TestCase):
    def test_count_query_does_not_filter_hidden_reviews(self):
        pkgs = [FakePackage(1), FakePackage(2)]
        db = build_db(pkgs, [(1, 1), (2, 1)])

        search(db, "popular")

        # The review-count query is the last query issued.
        count_query_index = db.query_calls - 1
        self.assertEqual(db.query_calls, 4)
        self.assertEqual(db.group_by_calls, 1)
        # Exactly one predicate (package_id IN ...) and no hidden-review filter.
        self.assertEqual(len(db.filter_args[count_query_index]), 1)
        self.assertNotIn("is_hidden", compiled_filters(db, count_query_index))

    def test_reviews_relationship_is_never_accessed(self):
        # FakePackage.reviews raises on access; a regression would surface here.
        pkgs = [FakePackage(1), FakePackage(2), FakePackage(3)]
        db = build_db(pkgs, [(1, 10), (2, 1), (3, 5)])

        out = search(db, "popular")

        self.assertEqual([p.id for p in out], [1, 3, 2])


class QueryCountTests(unittest.TestCase):
    def _run(self, n):
        pkgs = [FakePackage(i + 1) for i in range(n)]
        counts = [(p.id, p.id % 3) for p in pkgs]
        db = build_db(pkgs, counts)
        out = search(db, "popular")
        self.assertEqual(len(out), n)
        return db

    def test_one_package_uses_fixed_queries(self):
        self.assertEqual(self._run(1).query_calls, 4)

    def test_ten_packages_use_fixed_queries(self):
        self.assertEqual(self._run(10).query_calls, 4)

    def test_fifty_packages_use_fixed_queries(self):
        db = self._run(50)
        self.assertEqual(db.query_calls, 4)
        # Constant, not one review query per package.
        self.assertLess(db.query_calls, 50)

    def test_empty_result_skips_review_count_query(self):
        db = build_db([])

        out = search(db, "popular")

        self.assertEqual(out, [])
        # 2 lifecycle scans + 1 main scan; no count query.
        self.assertEqual(db.query_calls, 3)
        self.assertEqual(db.group_by_calls, 0)


class OtherSortModesTests(unittest.TestCase):
    def test_cheapest_is_unaffected_and_runs_no_count_query(self):
        pkgs = [FakePackage(1, price=300.0), FakePackage(2, price=100.0), FakePackage(3, price=200.0)]
        db = build_db(pkgs)

        out = search(db, "cheapest")

        self.assertEqual([p.id for p in out], [2, 3, 1])
        self.assertEqual(db.query_calls, 3)
        self.assertEqual(db.group_by_calls, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
