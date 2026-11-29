# F8 P5 — Package Search Price/Budget SQL Pre-filter

**Status:** Completed (implementation + audit follow-ups) — 2026-11-29
**Workstream:** Task 34 — Database & Query Performance, F8 P5 (Strategy 1)
**Branch:** `sprint/02-database-storage`

## What was delivered

`search_packages` in `backend/app/routers/packages.py` resolves each package's
unit price in Python (`_resolve_unit_price`) and filters on `unit * travelers`.
That pass remains the single source of truth. A conservative SQL pre-filter now
prunes the raw indexed `Package.price` column *before* rows are loaded, using
`_price_prefilter_bounds` + `_price_prefilter_condition`. The bounds are proven
supersets, so the pre-filter can only drop rows the Python filter would drop.

Audit follow-ups closed here:

- Focused PostgreSQL-specific tests for NaN and positive/negative infinity
  behaviour of `_price_prefilter_condition`.
- Explicit separation of mocked/compiled PostgreSQL dialect tests from real
  PostgreSQL integration tests in
  `backend/tests/test_package_search_price_prefilter.py`.
- A code comment on why `price - price != 0` retains non-finite float values.

## Verification

- Focused: `backend/tests/test_package_search_price_prefilter.py`.
- Full backend suite via the project virtual environment.

## Known limitations

- **L1 — Manual-priced rows are always retained.** Manual packages resolve their
  unit price from the opaque `prices` JSON, so the raw `price` bound cannot
  safely reason about them; the predicate keeps them unconditionally. On
  manual-heavy catalogs this limits how much the pre-filter can prune, because
  every manual row is a retained candidate regardless of the budget.
- **L2 — The reference test reuses production pricing helpers.** The parity
  reference in `test_package_search_price_prefilter.py` calls the same helpers
  (`_normalize_currency`, `_safe_number`, `_traveler_count`, `_resolve_unit_price`)
  as the endpoint. This makes it a good guard against pre-filter over-pruning but
  **not** a fully independent oracle: a bug shared by both paths would not be
  detected.
- **L3 — The predicate may not use the raw price index as a seek.** The
  condition wraps `price` in `COALESCE` inside an `OR` of several terms, so a
  planner may not be able to use the index on `packages.price` as an index seek
  for the range predicate. Pruning still reduces the loaded rowset, but the
  query may not be served purely by an index range scan.
- **L4 — Real PostgreSQL verification remains outstanding.** No disposable
  PostgreSQL instance was available, so the PostgreSQL-specific behaviour is
  covered only by tests that do not hit a server:
  - `CompiledPostgresDialectTests` — **mocked/compiled**: the predicate is
    compiled with `sqlalchemy.dialects.postgresql` and the emitted SQL is
    inspected in-process.
  - `PostgresFloatSemanticsModelTests` — a pure-Python **model** of PostgreSQL
    float8 comparison semantics.
  - `RealPostgresIntegrationTests` — **real PostgreSQL**, skipped unless
    `F8_P5_POSTGRES_DSN` points at a disposable instance; not executed in the
    default run.

  Server-side float8 NaN / ±Infinity retention and the effect of the guard on
  plan choice (see L3) are **NOT** verified and are **not** claimed to have
  passed. Note also that the guard is inert on SQLite, which stores `NaN` as
  `NULL` and evaluates `inf - inf` as `NULL`, so the retention behaviour cannot
  be exercised against the SQLite test database.

## Out of scope / not performed

- No production database connection opened; no migrations created or executed.
- No changes to the mathematical bounds, pricing behaviour, API behaviour,
  sorting, pagination, or `/packages/agency/me`.
- No commit or push performed as part of closing these follow-ups.
