"""Deterministic tests for the PostgreSQL advisory lock (C7 Stage 2, Layer B).

``_apply_lifecycle_updates`` runs a process-local throttle (Layer A) and, on
PostgreSQL, a transaction-level advisory lock (Layer B) so concurrent worker
*processes* do not duplicate the expiry/archive pass. These tests cover the
Layer B gate only; the throttle and in-process concurrency behaviour live in
``test_package_lifecycle_throttle.py``.

Mocked vs real PostgreSQL
-------------------------
No disposable PostgreSQL instance is available here, so every PostgreSQL
assertion in this module is a **mock**: the session double reports a
``postgresql`` dialect and returns a scripted ``pg_try_advisory_xact_lock``
result. These tests prove the *control flow* -- the SQL emitted, the
execute/skip decision taken, the local lock released -- and they do NOT prove
real server-side lock semantics. Verifying the actual cross-process lock would
require a live PostgreSQL instance (none is used, and no production connection
is ever opened).

Run with:
    backend/.venv/Scripts/python.exe tests/test_package_lifecycle_advisory_lock.py
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.routers import packages as packages_router  # noqa: E402

ENV_VAR = "PACKAGE_LIFECYCLE_THROTTLE_SECONDS"
EXPECTED_LOCK_SQL = "SELECT pg_try_advisory_xact_lock(:lock_key)"
EXPECTED_LOCK_KEY = 8385057620384755968


class _FakeClock:
    """Injectable replacement for ``packages_router._lifecycle_clock``."""

    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _FakeDialect:
    def __init__(self, name):
        self.name = name


class _FakeBind:
    def __init__(self, dialect_name):
        self.dialect = _FakeDialect(dialect_name)


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _SessionDouble:
    """Records ``execute`` calls and counts lifecycle-body SELECTs.

    ``dialect_name`` selects the Layer B branch. ``lock_granted`` scripts the
    ``pg_try_advisory_xact_lock`` result. A lifecycle body run issues exactly two
    ``query`` SELECTs; with no rows returned it neither adds nor commits.
    """

    def __init__(self, dialect_name, lock_granted=True):
        self._dialect_name = dialect_name
        self._lock_granted = lock_granted
        self.statements = []  # (sql, params)
        self.queries = 0
        self.commits = 0

    def get_bind(self):
        return _FakeBind(self._dialect_name)

    def execute(self, statement, params=None):
        self.statements.append((str(statement), params))
        return _ScalarResult(self._lock_granted)

    def query(self, *args, **kwargs):
        self.queries += 1
        return self

    def filter(self, *args, **kwargs):
        return self

    def all(self):
        return []

    def add(self, *args, **kwargs):  # pragma: no cover - no rows -> not reached
        raise AssertionError("no PackageStatusLog expected in a no-op run")

    def commit(self):  # pragma: no cover - no changes -> not reached
        raise AssertionError("no commit expected in a no-op run")

    def advisory_statements(self):
        return [sql for sql, _ in self.statements if "pg_try_advisory" in sql]


class _NoBindDb:
    """A bare double without ``get_bind`` (mirrors the throttle test doubles)."""

    def __init__(self):
        self.queries = 0

    def query(self, *args, **kwargs):
        self.queries += 1
        return self

    def filter(self, *args, **kwargs):
        return self

    def all(self):
        return []


class _AdvisoryBase(unittest.TestCase):
    def setUp(self):
        self._saved_env = os.environ.get(ENV_VAR)
        self._saved_clock = packages_router._lifecycle_clock
        self.clock = _FakeClock()
        packages_router._lifecycle_clock = self.clock
        packages_router._reset_lifecycle_throttle()

    def tearDown(self):
        packages_router._lifecycle_clock = self._saved_clock
        if self._saved_env is None:
            os.environ.pop(ENV_VAR, None)
        else:
            os.environ[ENV_VAR] = self._saved_env
        packages_router._reset_lifecycle_throttle()

    def _set_interval(self, value):
        os.environ[ENV_VAR] = str(value)


class PostgresAdvisoryLockTests(_AdvisoryBase):
    def test_lock_key_is_the_stable_64_bit_constant(self):
        self.assertEqual(packages_router.LIFECYCLE_ADVISORY_LOCK_KEY, EXPECTED_LOCK_KEY)

    def test_lock_acquired_permits_execution(self):
        self._set_interval(300)
        db = _SessionDouble("postgresql", lock_granted=True)

        packages_router._apply_lifecycle_updates(db)

        self.assertEqual(db.queries, 2)  # the body ran exactly once
        self.assertEqual(db.advisory_statements(), [EXPECTED_LOCK_SQL])
        # The lock key is bound as a parameter, never interpolated into the SQL.
        self.assertEqual(db.statements[0], (EXPECTED_LOCK_SQL, {"lock_key": EXPECTED_LOCK_KEY}))

    def test_lock_not_acquired_skips_execution(self):
        self._set_interval(300)
        db = _SessionDouble("postgresql", lock_granted=False)

        packages_router._apply_lifecycle_updates(db)

        self.assertEqual(db.queries, 0)  # the body was skipped
        self.assertEqual(db.advisory_statements(), [EXPECTED_LOCK_SQL])

    def test_failed_lock_releases_local_lock(self):
        self._set_interval(300)
        db = _SessionDouble("postgresql", lock_granted=False)

        packages_router._apply_lifecycle_updates(db)

        self.assertFalse(packages_router._lifecycle_lock.locked())

    def test_failed_lock_does_not_consume_the_interval(self):
        self._set_interval(300)
        blocked = _SessionDouble("postgresql", lock_granted=False)
        packages_router._apply_lifecycle_updates(blocked)
        self.assertEqual(blocked.queries, 0)

        # A skipped pass is not an attempt, so a retry that wins the lock runs
        # immediately rather than waiting out the 300s interval.
        granted = _SessionDouble("postgresql", lock_granted=True)
        packages_router._apply_lifecycle_updates(granted)
        self.assertEqual(granted.queries, 2)

    def test_body_exception_propagates_and_releases_local_lock(self):
        self._set_interval(300)

        class _FailingBody(_SessionDouble):
            def query(self, *args, **kwargs):
                raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            packages_router._apply_lifecycle_updates(_FailingBody("postgresql", True))

        self.assertFalse(packages_router._lifecycle_lock.locked())


class NonPostgresDialectTests(_AdvisoryBase):
    def test_sqlite_dialect_bypasses_advisory_sql(self):
        self._set_interval(300)
        # lock_granted is irrelevant: no advisory SQL should be issued at all.
        db = _SessionDouble("sqlite", lock_granted=False)

        packages_router._apply_lifecycle_updates(db)

        self.assertEqual(db.statements, [])  # no PostgreSQL-specific SQL
        self.assertEqual(db.queries, 2)  # existing behaviour preserved

    def test_session_without_get_bind_bypasses_advisory_sql(self):
        self._set_interval(300)
        db = _NoBindDb()

        packages_router._apply_lifecycle_updates(db)

        self.assertEqual(db.queries, 2)  # body runs; no dialect probing error


if __name__ == "__main__":
    unittest.main(verbosity=2)
