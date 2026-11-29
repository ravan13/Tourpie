# C7 Stage 2 — Package Lifecycle Throttling & Distributed Locking

**Status:** Completed — 2026-11-29
**Workstream:** Task 34 — Database & Query Performance, C7 (package lifecycle)
**Branch:** `sprint/02-database-storage`

## What was delivered

A two-layer guard around the package lifecycle pass (`_apply_lifecycle_updates`
in `backend/app/routers/packages.py`); the expiry/archive SQL, status
transitions, status logging and conditional commit behaviour are unchanged.

- **Layer A — process-local throttle.** A non-blocking `threading.Lock`
  (`_lifecycle_lock`) is acquired *before* the monotonic clock is read, so the
  interval check and the execute/skip decision are atomic inside one process.
  The attempt timestamp (`_lifecycle_last_run`) is recorded at attempt start, so
  a no-op or failed run consumes the interval. Default interval 300s
  (`PACKAGE_LIFECYCLE_THROTTLE_SECONDS`); interval `0` disables the time gate
  while keeping serialization. `_reset_lifecycle_throttle()` is thread-safe.
- **Layer B — PostgreSQL transaction-level advisory lock.** After the local gate
  allows execution, PostgreSQL sessions attempt
  `SELECT pg_try_advisory_xact_lock(:lock_key)` with the stable 64-bit key
  `8385057620384755968` (bound parameter). A failed acquisition skips execution
  immediately; the lock is transaction-scoped and released by the database at
  the end of the session transaction. No extra commit, rollback or session
  close is introduced.
- **Non-PostgreSQL dialects** bypass Layer B and preserve prior behaviour.

Layer B coordinates lifecycle passes across worker *processes* sharing the same
database; Layer A coordinates threads within one process.

## Verification

- Full backend suite via the project virtual environment: **539 tests — OK**.
- Focused (throttle + advisory-lock + lifecycle-updates + personalized
  recommendations): **47 tests — OK**.
- Query-count baselines re-validated (search/agency/personalized suites).

## Known operational constraints

- **M1 (Medium) — Advisory lock lifetime is the request transaction.**
  `pg_try_advisory_xact_lock` is transaction-scoped. When a pass makes no
  changes (no commit), the lock is held until the request's session closes
  (`get_db()`), i.e. potentially longer than the pass itself. Other workers
  correctly skip (non-blocking, no deadlock) and do not consume their local
  interval, so they retry on a later request — but the window can be occupied
  for the duration of a concurrent request.
- **M2 (Medium) — Real PostgreSQL integration testing is still required.**
  No disposable PostgreSQL instance was available. The PostgreSQL advisory
  tests are **mocked** (a session double reports a `postgresql` dialect and a
  scripted `pg_try_advisory_xact_lock` result) and prove client control flow
  only. Real server-side lock scoping and cross-connection contention are
  **NOT** verified. Real PostgreSQL integration testing has **not** been
  performed and is **not** claimed to have passed.
- **L1 (Low) — Writable primary required.** Advisory locks are disallowed in a
  read-only transaction, so this path requires a writable primary, not a
  read replica / hot standby.
- **L2 (Low) — PgBouncer statement pooling unsupported.** Transaction-scoped
  advisory locks are safe under PgBouncer *transaction* pooling (connection is
  pinned for the transaction) but unsupported under *statement* pooling.
- **L3 (Low) — Per-call bind lookup.** `Session.get_bind()` is consulted once
  per permitted pass; no measurable cost.
- **L4 (Low) — Readability nit.** The module-level `text` import is shadowed by
  the `text` parameter of `_detect_violation`; harmless (that function does not
  use the SQLAlchemy symbol).

## Out of scope / not performed

- No production database connection opened; no migrations created or executed.
- No commit or push performed as part of closing this stage.
