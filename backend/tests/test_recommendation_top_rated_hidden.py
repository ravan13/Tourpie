"""Focused tests for hidden-review filtering in ``/recommendations/top-rated`` (R7).

``get_top_rated_packages`` previously averaged and counted *all* reviews of a
package, including reviews flagged ``is_hidden=True``. It now applies
``Review.is_hidden IS false`` to the grouped aggregation, so hidden reviews no
longer contribute to the average rating or the review count used for ranking.

No database is used: ``db`` is a scripted fake and the router is imported
in-process. The emitted SQL predicate is compiled with the PostgreSQL dialect to
prove the hidden-review filter is part of the ranking query.

Run with:
    backend/.venv/Scripts/python.exe tests/test_recommendation_top_rated_hidden.py
"""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.dialects import postgresql  # noqa: E402
from app.routers import packages as packages_router  # noqa: E402
from app.routers import recommendations  # noqa: E402


class FakePackage:
    def __init__(self, pid):
        self.id = pid
        self.status = "active"
        self.start_date = None
        self.end_date = None
        self.created_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        self.images = None
        self.highlights = None
        self.prices = None


class FakeResult:
    """Chainable query stub recording every ``filter`` predicate."""

    def __init__(self, db, result):
        self._db = db
        self._result = result

    def join(self, *args, **kwargs):
        return self

    def filter(self, *args, **kwargs):
        self._db.filter_args[-1].append(args)
        return self

    def group_by(self, *args, **kwargs):
        self._db.group_by_calls += 1
        return self

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def all(self):
        return self._result if isinstance(self._result, list) else []


class FakeDb:
    """Scripted session. Consumes one queued result per ``query()`` call."""

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0
        self.filter_args = []
        self.group_by_calls = 0
        self.commit_calls = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        self.filter_args.append([])
        return FakeResult(self, self._results.pop(0) if self._results else [])

    def commit(self):
        self.commit_calls += 1


def build_db(packages):
    """Queue the two lifecycle scans and the top-rated scan.

    Query indices: 0 = expiring scan, 1 = archive scan, 2 = top-rated scan,
    3 = optional "fill with latest" fallback.
    """
    return FakeDb([[], [], packages])


def top_rated(db, limit=5):
    packages_router._reset_lifecycle_throttle()
    return recommendations.get_top_rated_packages(limit=limit, db=db)


def compiled_filters(db, query_index):
    parts = []
    for args in db.filter_args[query_index]:
        parts.extend(
            str(arg.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            for arg in args
        )
    return " ".join(parts)


class TopRatedHiddenReviewTests(unittest.TestCase):
    def test_ranking_query_filters_hidden_reviews(self):
        db = build_db([FakePackage(1), FakePackage(2)])

        top_rated(db, limit=2)

        # Two lifecycle scans + one ranking scan; no fallback needed.
        self.assertEqual(db.query_calls, 3)
        # The grouped aggregation still runs (ranking logic preserved).
        self.assertEqual(db.group_by_calls, 1)
        compiled = compiled_filters(db, 2)
        self.assertIn("is_hidden", compiled)
        self.assertIn("false", compiled.lower())

    def test_fallback_query_does_not_carry_hidden_filter(self):
        # Fewer than ``limit`` rated packages: a fallback "latest" query runs. It
        # selects packages (not review aggregates) and must stay unchanged.
        db = build_db([FakePackage(1)])
        db._results.append([FakePackage(2), FakePackage(3)])

        out = top_rated(db, limit=3)

        self.assertEqual([p.id for p in out], [1, 2, 3])
        self.assertEqual(db.query_calls, 4)
        self.assertIn("is_hidden", compiled_filters(db, 2))
        self.assertNotIn("is_hidden", compiled_filters(db, 3))

    def test_exact_limit_issues_no_fallback_query(self):
        db = build_db([FakePackage(1)])

        out = top_rated(db, limit=1)

        self.assertEqual([p.id for p in out], [1])
        self.assertEqual(db.query_calls, 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
