"""Deterministic tests for the process-local lifecycle throttle (C7 Stage 2 A).

``_apply_lifecycle_updates`` is wrapped by a per-process throttle: at most one
execution per ``PACKAGE_LIFECYCLE_THROTTLE_SECONDS`` (default 300), plus a
non-blocking lock that stops concurrent threads in the same process from
duplicating the pass.

These tests never sleep and never touch a real database: ``time.monotonic`` is
replaced with a fake clock and ``db`` is a counting/blocking double that records
how many times the lifecycle body ran (the body issues exactly two SELECTs per
run). This module only verifies the throttle wrapper; the preserved
expiry/archive/commit semantics live in ``test_package_lifecycle_updates.py``.

Run with:
    backend/.venv/Scripts/python.exe tests/test_package_lifecycle_throttle.py
"""

import os
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.routers import packages as packages_router  # noqa: E402

ENV_VAR = "PACKAGE_LIFECYCLE_THROTTLE_SECONDS"


class _FakeClock:
    """Injectable replacement for ``packages_router._lifecycle_clock``."""

    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _CountingDb:
    """Minimal session double; a lifecycle run issues exactly two SELECTs."""

    def __init__(self):
        self.queries = 0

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


class _BlockingDb(_CountingDb):
    """Blocks inside the first SELECT until ``release`` is set."""

    def __init__(self, entered, release):
        super().__init__()
        self._entered = entered
        self._release = release

    def query(self, *args, **kwargs):
        self.queries += 1
        if self.queries == 1:
            self._entered.set()
            self._release.wait(timeout=5)
        return self


class _FailingDb:
    """Every SELECT raises, to exercise the exception/failure path."""

    def query(self, *args, **kwargs):
        raise RuntimeError("boom")


class _ThrottleBase(unittest.TestCase):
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


class IntervalTests(_ThrottleBase):
    def test_first_invocation_executes(self):
        self._set_interval(300)
        db = _CountingDb()

        packages_router._apply_lifecycle_updates(db)

        self.assertEqual(db.queries, 2)

    def test_second_invocation_inside_interval_is_skipped(self):
        self._set_interval(300)
        first = _CountingDb()
        packages_router._apply_lifecycle_updates(first)
        self.assertEqual(first.queries, 2)

        self.clock.advance(299)
        second = _CountingDb()
        packages_router._apply_lifecycle_updates(second)

        self.assertEqual(second.queries, 0)

    def test_invocation_after_interval_executes_again(self):
        self._set_interval(300)
        packages_router._apply_lifecycle_updates(_CountingDb())

        self.clock.advance(300)  # the boundary is inclusive
        second = _CountingDb()
        packages_router._apply_lifecycle_updates(second)

        self.assertEqual(second.queries, 2)

    def test_zero_interval_allows_repeated_sequential_executions(self):
        self._set_interval(0)

        for _ in range(3):
            db = _CountingDb()
            packages_router._apply_lifecycle_updates(db)
            self.assertEqual(db.queries, 2)

    def test_noop_execution_still_advances_the_timestamp(self):
        self._set_interval(300)
        # A healthy run changes nothing yet must still consume the interval.
        packages_router._apply_lifecycle_updates(_CountingDb())

        self.clock.advance(10)
        skipped = _CountingDb()
        packages_router._apply_lifecycle_updates(skipped)

        self.assertEqual(skipped.queries, 0)


class ConfigurationTests(_ThrottleBase):
    def test_invalid_interval_falls_back_to_default(self):
        self.assertEqual(
            packages_router.DEFAULT_LIFECYCLE_THROTTLE_SECONDS, 300.0
        )
        for bad in ("not-a-number", "", "   ", "-5", "nan"):
            with self.subTest(value=bad):
                os.environ[ENV_VAR] = bad
                self.assertEqual(
                    packages_router._lifecycle_throttle_seconds(),
                    packages_router.DEFAULT_LIFECYCLE_THROTTLE_SECONDS,
                )

    def test_missing_interval_uses_default(self):
        os.environ.pop(ENV_VAR, None)
        self.assertEqual(
            packages_router._lifecycle_throttle_seconds(),
            packages_router.DEFAULT_LIFECYCLE_THROTTLE_SECONDS,
        )


class ConcurrencyTests(_ThrottleBase):
    def test_concurrent_invocation_does_not_run_body_twice(self):
        self._set_interval(0)  # test exclusivity, not the time gate
        entered = threading.Event()
        release = threading.Event()
        active = _BlockingDb(entered, release)
        errors = []

        def worker():
            try:
                packages_router._apply_lifecycle_updates(active)
            except Exception as exc:  # pragma: no cover - regression signal
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(
                entered.wait(timeout=5), "worker never entered the lifecycle body"
            )
            other = _CountingDb()
            # While the first pass holds the lock, this call must return without
            # running the body a second time.
            packages_router._apply_lifecycle_updates(other)
            self.assertEqual(other.queries, 0)
        finally:
            release.set()
            thread.join(timeout=5)

        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(active.queries, 2)  # the body ran exactly once

    def test_check_acquire_race_runs_lifecycle_once(self):
        """The check/acquire race must not run the pass twice.

        ``_lifecycle_last_run`` is seeded stale, so the interval already reads as
        elapsed. A first caller blocks inside the body while *holding* the lock;
        the racing caller that comes in during the run therefore observes a
        stale-looking interval. Because the interval is re-evaluated only while
        holding the same lock, the racing caller must skip. Were the interval
        evaluated *before* taking the lock instead, the racing caller could latch
        its "elapsed" decision and execute a second pass once the lock was free.
        """
        self._set_interval(300)
        # Elapsed relative to the fake clock: every caller sees a due interval.
        packages_router._lifecycle_last_run = self.clock.now - 1000

        entered = threading.Event()
        release = threading.Event()
        running = _BlockingDb(entered, release)
        racing = _CountingDb()
        errors = []

        def run(db):
            try:
                packages_router._apply_lifecycle_updates(db)
            except Exception as exc:  # pragma: no cover - regression signal
                errors.append(exc)

        first = threading.Thread(target=run, args=(running,))
        first.start()
        try:
            self.assertTrue(entered.wait(timeout=5), "first pass never started")
            # The first pass is mid-run and holds the lock; race a second caller
            # in against it.
            racer = threading.Thread(target=run, args=(racing,))
            racer.start()
            racer.join(timeout=5)
            self.assertFalse(racer.is_alive())
        finally:
            release.set()
            first.join(timeout=5)

        self.assertFalse(first.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(running.queries, 2)  # the body ran exactly once
        self.assertEqual(racing.queries, 0)  # the racing caller skipped
        # The single execution still recorded its attempt timestamp.
        self.assertEqual(packages_router._lifecycle_last_run, self.clock.now)


class FailureTests(_ThrottleBase):
    def test_failed_execution_propagates_and_consumes_interval(self):
        self._set_interval(300)

        with self.assertRaises(RuntimeError):
            packages_router._apply_lifecycle_updates(_FailingDb())

        # The finally block released the process-local lock ...
        self.assertFalse(packages_router._lifecycle_lock.locked())
        # ... and the failed attempt still consumed the interval.
        self.clock.advance(10)
        skipped = _CountingDb()
        packages_router._apply_lifecycle_updates(skipped)
        self.assertEqual(skipped.queries, 0)

    def test_retry_allowed_after_interval_following_failure(self):
        self._set_interval(300)

        with self.assertRaises(RuntimeError):
            packages_router._apply_lifecycle_updates(_FailingDb())

        self.clock.advance(300)
        retry = _CountingDb()
        packages_router._apply_lifecycle_updates(retry)

        self.assertEqual(retry.queries, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
