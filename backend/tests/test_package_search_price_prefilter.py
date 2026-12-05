"""Parity tests for the F8 P5 Strategy 1 conservative price pre-filter.

``search_packages`` now applies a conservative SQL pre-filter on the raw indexed
``Package.price`` column *before* loading rows, while the existing Python pass
(``_resolve_unit_price`` x travelers) stays the authoritative filter. The SQL
bounds are proven supersets, so the pre-filter must never drop a row the Python
reference accepts.

These tests run against a disposable in-memory SQLite database (never production)
and compare the endpoint's result set with an independent Python-only reference
over a dataset covering auto/manual pricing, every supported currency, an
unsupported/blank currency parameter, malformed/None/non-dict price JSON,
zero/negative prices, and traveler-count variations. Extra tests assert the
pre-filter actually prunes candidate rows and compiles into the main SELECT.

Run with:
    backend/.venv/Scripts/python.exe tests/test_package_search_price_prefilter.py

PostgreSQL test categories (kept clearly separated):

  * ``CompiledPostgresDialectTests`` — MOCKED/COMPILED. The pre-filter predicate
    is compiled with ``sqlalchemy.dialects.postgresql`` and the emitted SQL is
    inspected in-process. No PostgreSQL server is contacted.
  * ``PostgresFloatSemanticsModelTests`` — a pure-Python MODEL of PostgreSQL
    float8 comparison semantics (NaN sorts above every value) pinning the
    NaN / +Infinity / -Infinity retention that SQLite cannot express.
  * ``RealPostgresIntegrationTests`` — REAL PostgreSQL, skipped unless
    ``F8_P5_POSTGRES_DSN`` points at a disposable instance. Not executed in the
    default run; real PostgreSQL verification remains outstanding
    (see ``docs/F8_P5_PRICE_PREFILTER.md``).
"""

import json
import math
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.dialects import postgresql  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import packages as packages_router  # noqa: E402


# 2 lifecycle scans + 1 main SELECT (the NULL back-fills moved to a migration).
FIXED_QUERIES = 3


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

    def statements(self):
        return [statement for statement, _ in self.records]

    def close(self):
        event.remove(self._engine, "before_cursor_execute", self._handler)


def reference_ids(
    rows,
    *,
    currency=None,
    people=1,
    adults=None,
    children=None,
    teenagers=None,
    infants=None,
    budget=None,
    min_budget=None,
    max_budget=None,
):
    """Python-only reference for the authoritative budget filter.

    Mirrors the endpoint's post-``query.all()`` loop: precedence of
    ``max_budget`` over ``budget``, ``_safe_number`` clamping, the traveler-count
    rule and the inclusive ``total >= min`` / ``total <= max`` boundaries.
    """
    resolved_currency = packages_router._normalize_currency(currency)
    effective_max = max_budget if max_budget is not None else budget
    effective_min = min_budget
    safe_max = (
        packages_router._safe_number(effective_max) if effective_max is not None else None
    )
    safe_min = (
        packages_router._safe_number(effective_min) if effective_min is not None else None
    )
    if safe_max is None and safe_min is None:
        return [p.id for p in rows]
    safe_people = packages_router._traveler_count(people, adults, children, teenagers, infants)
    out = []
    for p in rows:
        unit = packages_router._resolve_unit_price(p, resolved_currency)
        total = unit * safe_people
        if safe_min is not None and total < float(safe_min):
            continue
        if safe_max is not None and total > float(safe_max):
            continue
        out.append(p.id)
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
        price,
        pricing_mode="auto",
        base_currency="USD",
        prices=None,
        duration=3,
    ):
        pkg = models.Package(
            title=title,
            description="d",
            price=price,
            status="active",
            destination="Baku",
            duration_days=duration,
            capacity=2,
            pricing_mode=pricing_mode,
            base_currency=base_currency,
            prices=prices,
            agency=self.agency,
            start_date=None,
            end_date=None,
        )
        self.db.add(pkg)
        return pkg

    def _finalize(self):
        self.db.commit()
        self.db.expunge_all()

    def _search(self, **kwargs):
        self.counter.reset()
        # Force the lifecycle pass to run so the fixed query count stays valid
        # under the C7 Stage 2 process-local throttle.
        packages_router._reset_lifecycle_throttle()
        return packages_router.search_packages(db=self.db, **kwargs)

    def _all_rows(self):
        return self.db.query(models.Package).order_by(models.Package.id).all()

    def _ids(self, items):
        return sorted(p.id for p in items)


class DatasetMixin:
    """Every row survives the base visibility window (active, NULL dates)."""

    def build_dataset(self):
        self._package("auto_usd", 100.0, base_currency="USD")
        self._package("auto_eur", 100.0, base_currency="EUR")
        self._package("auto_rub", 100.0, base_currency="RUB")
        self._package("auto_try", 100.0, base_currency="TRY")
        self._package("auto_azn", 100.0, base_currency="AZN")
        self._package("auto_none", 100.0, base_currency=None)
        self._package("auto_gbp", 100.0, base_currency="GBP")
        self._package("auto_zero", 0.0, base_currency="USD")
        self._package("auto_neg", -50.0, base_currency="USD")
        self._package("auto_dur0", 100.0, base_currency="USD", duration=0)
        self._package("auto_rub_big", 50000.0, base_currency="RUB")
        self._package("auto_rub_exact", 92.0, base_currency="RUB")

        self._package(
            "man_usd",
            100.0,
            pricing_mode="manual",
            prices=json.dumps({"USD": 100, "EUR": 50}),
        )
        self._package("man_noprices", 100.0, pricing_mode="manual", prices=None)
        self._package("man_badjson", 100.0, pricing_mode="manual", prices="not-json")
        self._package("man_list", 100.0, pricing_mode="manual", prices="[1, 2, 3]")
        self._package(
            "man_badkey", 100.0, pricing_mode="manual", prices=json.dumps({"USD": 100, "ZZZ": 7})
        )
        self._package(
            "man_badvalue", 100.0, pricing_mode="manual", prices=json.dumps({"USD": "abc"})
        )
        self._package(
            "man_eur",
            200.0,
            pricing_mode="manual",
            base_currency="EUR",
            prices=json.dumps({"EUR": 200, "USD": 150}),
        )
        self._finalize()


class ParityMatrixTests(_Base, DatasetMixin):
    CASES = [
        {},
        {"budget": 100},
        {"max_budget": 100},
        {"min_budget": 50},
        {"min_budget": 50, "max_budget": 200},
        {"min_budget": 0},
        {"budget": 0},
        {"min_budget": 200, "max_budget": 50},
        {"max_budget": 100, "people": 3},
        {"max_budget": 300, "adults": 2, "children": 1},
        {"min_budget": 100, "adults": 0, "children": 0},
        {"max_budget": 200, "children": -3},
        {"budget": 150, "people": 0},
        {"min_budget": 100, "max_budget": 100000},
    ]
    CURRENCIES = [None, "USD", "EUR", "RUB", "AZN", "TRY", "GBP", "usd", ""]

    def test_full_parity_matrix(self):
        self.build_dataset()
        rows = self._all_rows()
        for currency in self.CURRENCIES:
            for case in self.CASES:
                kwargs = dict(case)
                if currency is not None:
                    kwargs["currency"] = currency
                items = self._search(**kwargs)
                expected = reference_ids(
                    rows,
                    currency=currency,
                    people=case.get("people", 1),
                    adults=case.get("adults"),
                    children=case.get("children"),
                    teenagers=case.get("teenagers"),
                    infants=case.get("infants"),
                    budget=case.get("budget"),
                    min_budget=case.get("min_budget"),
                    max_budget=case.get("max_budget"),
                )
                self.assertEqual(
                    self._ids(items),
                    sorted(expected),
                    msg=f"currency={currency!r} case={case!r}",
                )

    def test_prefilter_never_excludes_accepted_rows(self):
        # Explicit one-directional superset check over the matrix.
        self.build_dataset()
        rows = self._all_rows()
        for currency in self.CURRENCIES:
            for case in self.CASES:
                kwargs = dict(case)
                if currency is not None:
                    kwargs["currency"] = currency
                got = set(self._ids(self._search(**kwargs)))
                accepted = set(
                    reference_ids(
                        rows,
                        currency=currency,
                        people=case.get("people", 1),
                        adults=case.get("adults"),
                        children=case.get("children"),
                        teenagers=case.get("teenagers"),
                        infants=case.get("infants"),
                        budget=case.get("budget"),
                        min_budget=case.get("min_budget"),
                        max_budget=case.get("max_budget"),
                    )
                )
                self.assertTrue(
                    accepted.issubset(got),
                    msg=f"dropped accepted rows for currency={currency!r} case={case!r}",
                )


class ManualRetentionTests(_Base):
    def test_manual_rows_outside_price_bounds_are_kept(self):
        # A manual package whose raw price is far above the budget still resolves
        # through its ``prices`` JSON, so it must not be pruned by the raw bound.
        self._package(
            "man_cheap_in_usd",
            100000.0,
            pricing_mode="manual",
            prices=json.dumps({"USD": 10}),
        )
        self._package("auto_pricey", 100000.0)
        self._finalize()
        rows = self._all_rows()

        items = self._search(max_budget=50)
        expected = reference_ids(rows, max_budget=50)

        self.assertEqual(self._ids(items), sorted(expected))
        self.assertIn("man_cheap_in_usd", [p.title for p in items])
        self.assertNotIn("auto_pricey", [p.title for p in items])


class InclusiveBoundaryTests(_Base):
    def test_exact_boundaries_across_conversion(self):
        # RUB base 92 -> USD unit is exactly 1.0 (92 / 92).
        self._package("rub92", 92.0, base_currency="RUB")
        self._package("rub93", 93.0, base_currency="RUB")
        self._finalize()
        rows = self._all_rows()

        for case in (
            {"currency": "USD", "min_budget": 1.0},
            {"currency": "USD", "max_budget": 1.0},
            {"currency": "USD", "min_budget": 1.0, "max_budget": 1.0},
        ):
            items = self._search(**case)
            expected = reference_ids(rows, **case)
            self.assertEqual(self._ids(items), sorted(expected), msg=str(case))

        # Exact inclusive boundary: min == max == 1.0 keeps rub92 (unit exactly 1.0).
        exact = self._search(currency="USD", min_budget=1.0, max_budget=1.0)
        self.assertEqual(self._ids(exact), [rows[0].id])

        # One ulp tighter excludes it; the SQL bounds stay supersets of the reference.
        tighter = self._search(currency="USD", max_budget=0.9999999)
        self.assertEqual(self._ids(tighter), sorted(reference_ids(rows, currency="USD", max_budget=0.9999999)))
        self.assertEqual(tighter, [])


class ReductionTests(_Base):
    def test_prefilter_reduces_candidate_rows_no_currency(self):
        for i in range(20):
            self._package(f"P{i}", price=float((i + 1) * 100))
        self._finalize()
        all_rows = self._all_rows()

        # No currency param -> unit == price, so the upper bound is tight.
        bounds = packages_router._price_prefilter_bounds(None, 1, None, 500.0)
        self.assertIsNotNone(bounds)
        kept = (
            self.db.query(models.Package)
            .filter(packages_router._price_prefilter_condition(*bounds))
            .all()
        )

        self.assertLess(len(kept), len(all_rows))
        accepted = reference_ids(all_rows, max_budget=500.0)
        self.assertTrue({p.id for p in kept}.issuperset(set(accepted)))
        self.assertEqual(len(kept), len(accepted))

    def test_prefilter_reduces_candidate_rows_lower_bound(self):
        for i in range(20):
            self._package(f"P{i}", price=float((i + 1) * 100))
        self._finalize()
        all_rows = self._all_rows()

        bounds = packages_router._price_prefilter_bounds("USD", 1, 1000.0, None)
        self.assertIsNotNone(bounds)
        kept = (
            self.db.query(models.Package)
            .filter(packages_router._price_prefilter_condition(*bounds))
            .all()
        )
        self.assertLess(len(kept), len(all_rows))
        accepted = reference_ids(all_rows, currency="USD", min_budget=1000.0)
        self.assertTrue({p.id for p in kept}.issuperset(set(accepted)))


class QueryCharacteristicTests(_Base, DatasetMixin):
    def test_prefilter_is_compiled_into_main_select(self):
        self.build_dataset()
        self._search(max_budget=200)
        main = "\n".join(self.counter.statements()).lower()
        # The pre-filter predicate wraps the raw price column in COALESCE.
        self.assertIn("coalesce(packages.price", main)

    def test_query_count_unchanged_with_budget(self):
        self.build_dataset()
        self._search()
        baseline = self.counter.count()
        self._search(min_budget=50, max_budget=200)
        self.assertEqual(self.counter.count(), baseline)
        self.assertEqual(baseline, FIXED_QUERIES)

    def test_no_prefilter_when_no_usable_bound(self):
        self.build_dataset()
        self._search()
        # No budget params -> no COALESCE-based price predicate is added.
        self.assertNotIn("coalesce(packages.price", "\n".join(self.counter.statements()).lower())


class BoundsMathTests(unittest.TestCase):
    def test_rate_bounds(self):
        self.assertEqual(packages_router._rate_bounds(), (0.92, 92.0))

    def test_traveler_count_variations(self):
        tc = packages_router._traveler_count
        self.assertEqual(tc(1, None, None, None, None), 1)
        self.assertEqual(tc(5, None, None, None, None), 5)
        self.assertEqual(tc(0, None, None, None, None), 1)
        self.assertEqual(tc(-4, None, None, None, None), 1)
        self.assertEqual(tc(5, 2, 1, None, None), 3)
        self.assertEqual(tc(None, 0, 0, 0, 0), 1)
        self.assertEqual(tc(None, None, -3, None, None), 1)
        self.assertEqual(tc(5, 2, None, None, None), 2)

    def test_bounds_none_when_no_applicable_side(self):
        b = packages_router._price_prefilter_bounds
        self.assertIsNone(b(None, 1, None, None))
        self.assertIsNone(b("USD", 1, None, None))
        self.assertIsNone(b(None, 1, 0, None))
        self.assertIsNone(b("USD", 1, 0, None))

    def test_bounds_math(self):
        b = packages_router._price_prefilter_bounds
        # No currency: unit == price.
        lower, upper = b(None, 1, None, 100.0)
        self.assertIsNone(lower)
        self.assertAlmostEqual(upper, 100.0, places=4)
        lower, upper = b(None, 2, 100.0, None)
        self.assertAlmostEqual(lower, 50.0, places=4)
        self.assertIsNone(upper)
        # USD requested: extremes are EUR (0.92) for the lower side and RUB (92) for the upper.
        lower, upper = b("USD", 1, None, 100.0)
        self.assertAlmostEqual(upper, 9200.0, places=4)
        lower, upper = b("USD", 1, 100.0, None)
        self.assertAlmostEqual(lower, 92.0, places=4)
        # EUR requested: lower-side extreme is EUR itself -> exact.
        lower, upper = b("EUR", 1, 100.0, None)
        self.assertAlmostEqual(lower, 100.0, places=4)


def pg_prefilter_keeps(price, pricing_mode, lower, upper):
    """Pure-Python MODEL of the emitted predicate under PostgreSQL float8 rules.

    This is NOT a database round-trip. It mirrors
    ``_price_prefilter_condition`` together with PostgreSQL's comparison
    semantics, where NaN sorts *above* every value (so a bare ``price <= upper``
    would reject it) while +Infinity / -Infinity behave like ordinary extremes.
    ``price - price`` is NaN for NaN, +Infinity and -Infinity, and PostgreSQL
    evaluates ``NaN <> 0`` as TRUE, so every non-finite row is kept.
    """
    if pricing_mode == "manual":
        return True
    if price is not None and (math.isnan(price) or math.isinf(price)):
        return True
    base = 0.0 if price is None else price  # func.coalesce(price, 0.0)
    if lower is not None and base < lower:
        return False
    if upper is not None and base > upper:
        return False
    return True


def pg_range_only_keeps(price, lower, upper):
    """MODEL of the range terms *without* the non-finite guard (contrast only).

    Shows what the predicate would do if the ``(price - price) != 0`` guard were
    absent: PostgreSQL's NaN ordering fails a finite upper bound and the bounds
    exclude ±Infinity, so non-finite rows would be pruned.
    """
    if price is not None and math.isnan(price):
        return upper is None
    base = 0.0 if price is None else price
    if lower is not None and base < lower:
        return False
    if upper is not None and base > upper:
        return False
    return True


class CompiledPostgresDialectTests(unittest.TestCase):
    """MOCKED/COMPILED PostgreSQL dialect checks -- no server is contacted.

    ``_price_prefilter_condition`` is compiled with ``postgresql.dialect()`` and
    the emitted SQL is inspected in-process. These tests cannot prove server-side
    float8 behaviour; that is covered by the model tests below and, opt-in, by
    ``RealPostgresIntegrationTests``.
    """

    def _sql(self, lower, upper):
        cond = packages_router._price_prefilter_condition(lower, upper)
        return str(
            cond.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )

    def test_predicate_compiles_for_postgresql(self):
        sql = self._sql(10.0, 1000.0)
        self.assertIn("packages.pricing_mode = 'manual'", sql)
        self.assertIn("coalesce(packages.price, 0.0)", sql)

    def test_non_finite_guard_is_self_subtraction(self):
        # The guard that preserves NaN / ±Infinity is ``price - price != 0``.
        self.assertIn("packages.price - packages.price != 0.0", self._sql(10.0, 1000.0))

    def test_guard_and_manual_terms_are_or_siblings(self):
        # Both preservation terms must be OR-ed with (never AND-ed into) the
        # range group, otherwise a non-finite price failing the range is pruned.
        sql = self._sql(10.0, 1000.0)
        self.assertRegex(sql, re.escape("packages.pricing_mode = 'manual'") + r" OR ")
        self.assertRegex(sql, re.escape("packages.price - packages.price != 0.0") + r" OR ")


class PostgresFloatSemanticsModelTests(unittest.TestCase):
    """MODEL of PostgreSQL float8 NaN / ±Infinity retention (no server).

    SQLite coerces ``inf - inf`` and NaN to NULL, so the guard is inert there and
    the divergence cannot be exercised against SQLite. This class pins the
    PostgreSQL behaviour the guard exists to guarantee.
    """

    LOWER = 10.0
    UPPER = 1000.0

    def test_nan_retained_under_finite_bounds(self):
        self.assertTrue(pg_prefilter_keeps(float("nan"), "auto", self.LOWER, self.UPPER))

    def test_positive_infinity_retained(self):
        self.assertTrue(pg_prefilter_keeps(float("inf"), "auto", self.LOWER, self.UPPER))

    def test_negative_infinity_retained(self):
        self.assertTrue(pg_prefilter_keeps(float("-inf"), "auto", self.LOWER, self.UPPER))

    def test_manual_non_finite_rows_retained(self):
        self.assertTrue(pg_prefilter_keeps(float("inf"), "manual", self.LOWER, self.UPPER))
        self.assertTrue(pg_prefilter_keeps(float("nan"), "manual", self.LOWER, self.UPPER))

    def test_range_only_predicate_would_prune_non_finite(self):
        # Contrast: the guard is what keeps non-finite rows; without it the
        # PostgreSQL range comparison rejects them.
        self.assertFalse(pg_range_only_keeps(float("nan"), self.LOWER, self.UPPER))
        self.assertFalse(pg_range_only_keeps(float("inf"), self.LOWER, self.UPPER))

    def test_finite_rows_are_still_bounded(self):
        self.assertTrue(pg_prefilter_keeps(500.0, "auto", self.LOWER, self.UPPER))
        self.assertFalse(pg_prefilter_keeps(5.0, "auto", self.LOWER, self.UPPER))
        self.assertFalse(pg_prefilter_keeps(5000.0, "auto", self.LOWER, self.UPPER))

    def test_null_price_falls_back_to_coalesce_zero(self):
        # NULL price -> coalesce 0.0: a positive lower bound prunes it, matching
        # the Python reference (a 0 unit price cannot satisfy min_budget > 0).
        self.assertFalse(pg_prefilter_keeps(None, "auto", self.LOWER, None))
        self.assertTrue(pg_prefilter_keeps(None, "auto", None, self.UPPER))


_POSTGRES_DSN = os.environ.get("F8_P5_POSTGRES_DSN")


@unittest.skipUnless(
    _POSTGRES_DSN,
    "REAL PostgreSQL integration test -- requires F8_P5_POSTGRES_DSN to a "
    "disposable instance; skipped by default (see docs/F8_P5_PRICE_PREFILTER.md).",
)
class RealPostgresIntegrationTests(unittest.TestCase):
    """REAL PostgreSQL integration test -- NOT executed in the default run.

    Unlike the mocked/compiled and model tests above, this exercises a live
    ``double precision`` probe against a disposable PostgreSQL instance so the
    server-side float8 NaN / ±Infinity retention of the pre-filter guard is
    verified for real. It is skipped unless ``F8_P5_POSTGRES_DSN`` is set; real
    PostgreSQL verification is otherwise outstanding.
    """

    def test_non_finite_rows_survive_the_guard(self):
        engine = create_engine(_POSTGRES_DSN)
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql("CREATE TEMP TABLE f8_p5_probe (price double precision)")
                conn.exec_driver_sql(
                    "INSERT INTO f8_p5_probe (price) VALUES "
                    "('NaN'), ('Infinity'), ('-Infinity'), (100.0)"
                )
                # Empty finite range so only the non-finite guard can keep rows.
                rows = conn.exec_driver_sql(
                    "SELECT price FROM f8_p5_probe "
                    "WHERE (price - price) <> 0 "
                    "OR (coalesce(price, 0.0) >= %s AND coalesce(price, 0.0) <= %s)",
                    (1000.0, 101.0),
                ).fetchall()
        finally:
            engine.dispose()
        self.assertEqual(len(rows), 3)
        self.assertEqual([r[0] for r in rows if r[0] == 100.0], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
