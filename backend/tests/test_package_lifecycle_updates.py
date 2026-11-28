"""Regression tests for the narrowed package lifecycle expiry query (F8 P6 P0).

``_apply_lifecycle_updates`` used to load every non-archived package whose
``end_date`` was in the past, including packages already in a terminal state
(``expired``), on every request. The first expiry SELECT now excludes terminal
statuses (``expired`` / ``archived``) while staying NULL-tolerant, so
already-expired rows are no longer re-materialised on each call. All other
behaviour — NULL backfills, expiry/archive transitions, status logs, commit
gating and ``AUTO_ARCHIVE_DAYS`` handling — is unchanged.

Isolated in-memory SQLite only; never a production or external database.

Run with:
    backend/.venv/Scripts/python.exe tests/test_package_lifecycle_updates.py
"""

import datetime
import os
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

    def find(self, statement_fragment):
        return [
            (s, p)
            for s, p in self.records
            if statement_fragment in s
        ]

    def close(self):
        event.remove(self._engine, "before_cursor_execute", self._handler)


class _CommitWatcher:
    def __init__(self, session):
        self.commits = 0
        self._session = session
        self._handler = self._on_commit
        event.listen(session, "after_commit", self._handler)

    def _on_commit(self, session):
        self.commits += 1

    def close(self):
        event.remove(self._session, "after_commit", self._handler)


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
        self.today = packages_router._today_utc()

    def tearDown(self):
        self.counter.close()
        self.db.close()
        self.engine.dispose()

    # --- helpers ---------------------------------------------------------
    def _day(self, offset):
        return self.today + datetime.timedelta(days=offset)

    def _package(self, title="P", status="active", end_off=None, start_off=None):
        pkg = models.Package(
            title=title,
            description="d",
            price=100.0,
            status=status,
            destination="Baku",
            duration_days=2,
            capacity=2,
            start_date=None if start_off is None else self._day(start_off),
            end_date=None if end_off is None else self._day(end_off),
        )
        self.db.add(pkg)
        return pkg

    def _finalize(self):
        self.db.commit()
        self.db.expunge_all()

    def _run(self):
        self.counter.reset()
        packages_router._apply_lifecycle_updates(self.db)

    def _expiry_statements(self):
        # The expiry SELECT uses a strict ``end_date < ?`` bound.
        return [
            (s, p)
            for s, p in self.counter.records
            if "from packages" in s.lower() and "end_date < ?" in s
        ]

    def _archive_statements(self):
        return [
            (s, p)
            for s, p in self.counter.records
            if "from packages" in s.lower() and "end_date <= ?" in s
        ]

    def _status_logs(self):
        return self.db.query(models.PackageStatusLog).all()


class TransitionTests(_Base):
    def test_active_with_past_end_date_transitions_to_expired(self):
        self._package("A", status="active", end_off=-1)
        self._finalize()

        self._run()

        pkg = self.db.query(models.Package).filter_by(title="A").one()
        self.assertEqual(pkg.status, "expired")
        logs = self._status_logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].new_status, "expired")
        self.assertEqual(logs[0].reason, "auto_expired")

    def test_active_with_future_end_date_untouched(self):
        self._package("F", status="active", end_off=5)
        self._finalize()

        self._run()

        pkg = self.db.query(models.Package).filter_by(title="F").one()
        self.assertEqual(pkg.status, "active")
        self.assertEqual(self._status_logs(), [])


class ExpiryQueryNarrowingTests(_Base):
    def test_expiry_query_excludes_terminal_statuses(self):
        # One row in each state; only the non-terminal one should qualify.
        self._package("active_old", status="active", end_off=-1)
        self._package("expired_old", status="expired", end_off=-1)
        self._package("archived_old", status="archived", end_off=-1)
        self._finalize()

        self._run()

        stmts = self._expiry_statements()
        self.assertEqual(len(stmts), 1)
        statement, parameters = stmts[0]
        # The predicate must structurally exclude both terminal statuses.
        self.assertIn("not in", statement.lower())
        if isinstance(parameters, dict):
            values = list(parameters.values())
        elif isinstance(parameters, (tuple, list)):
            values = list(parameters)
        else:
            values = [parameters]
        self.assertIn("expired", values)
        self.assertIn("archived", values)

    def test_already_expired_package_is_not_selected_again(self):
        self._package("E", status="expired", end_off=-1)
        self._finalize()

        self._run()

        pkg = self.db.query(models.Package).filter_by(title="E").one()
        self.assertEqual(pkg.status, "expired")  # untouched
        self.assertEqual(self._status_logs(), [])  # no re-transition / no log

    def test_archived_package_is_not_selected(self):
        self._package("R", status="archived", end_off=-1)
        self._finalize()

        self._run()

        pkg = self.db.query(models.Package).filter_by(title="R").one()
        self.assertEqual(pkg.status, "archived")
        self.assertEqual(self._status_logs(), [])


class NullBackfillTests(_Base):
    def test_null_status_backfilled_to_active(self):
        # No past end_date -> only the status backfill should apply.
        self._package("N", status=None, end_off=None)
        self._finalize()

        self._run()

        pkg = self.db.query(models.Package).filter_by(title="N").one()
        self.assertEqual(pkg.status, "active")
        self.assertEqual(self._status_logs(), [])

    def test_null_status_with_past_end_date_still_expires(self):
        # NULL status is backfilled to active, then expired by the same run.
        self._package("N2", status=None, end_off=-1)
        self._finalize()

        self._run()

        pkg = self.db.query(models.Package).filter_by(title="N2").one()
        self.assertEqual(pkg.status, "expired")
        self.assertEqual(len(self._status_logs()), 1)


class IdempotencyTests(_Base):
    def test_repeated_execution_does_not_duplicate_logs(self):
        self._package("A", status="active", end_off=-1)
        self._finalize()

        self._run()
        self.db.expunge_all()
        self._run()

        self.assertEqual(len(self._status_logs()), 1)
        pkg = self.db.query(models.Package).filter_by(title="A").one()
        self.assertEqual(pkg.status, "expired")


class ArchiveTransitionTests(_Base):
    def test_archive_transition_unchanged(self):
        # Expired and past the default 30-day archive cutoff.
        self._package("X", status="expired", end_off=-40)
        self._finalize()

        self._run()

        pkg = self.db.query(models.Package).filter_by(title="X").one()
        self.assertEqual(pkg.status, "archived")
        self.assertIsNotNone(pkg.archived_at)
        logs = self._status_logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].new_status, "archived")
        self.assertEqual(logs[0].reason, "auto_archived")

    def test_archive_query_unchanged_predicate(self):
        self._package("X", status="expired", end_off=-40)
        self._finalize()

        self._run()

        stmts = self._archive_statements()
        self.assertEqual(len(stmts), 1)
        # The second SELECT is untouched: it still keys on status == 'expired'.
        self.assertNotIn("not in", stmts[0][0].lower())


class CommitGatingTests(_Base):
    def test_noop_execution_does_not_commit(self):
        # All rows healthy: no NULL backfills, nothing expiring or archivable.
        self._package("A", status="active", end_off=10)
        self._package("B", status="active", end_off=None)
        self._finalize()

        watcher = _CommitWatcher(self.db)
        try:
            self._run()
        finally:
            watcher.close()

        self.assertEqual(watcher.commits, 0)
        self.assertEqual(self.counter.count(), 5)  # 3 UPDATEs + 2 SELECTs

    def test_transition_commits(self):
        self._package("A", status="active", end_off=-1)
        self._finalize()

        watcher = _CommitWatcher(self.db)
        try:
            self._run()
        finally:
            watcher.close()

        self.assertEqual(watcher.commits, 1)


class AutoArchiveEnvTests(_Base):
    def test_zero_archive_days_argument(self):
        original = os.environ.get("AUTO_ARCHIVE_DAYS")
        os.environ["AUTO_ARCHIVE_DAYS"] = "0"
        try:
            self._package("X", status="expired", end_off=-1)
            self._finalize()

            self._run()

            pkg = self.db.query(models.Package).filter_by(title="X").one()
            self.assertEqual(pkg.status, "archived")
        finally:
            if original is None:
                os.environ.pop("AUTO_ARCHIVE_DAYS", None)
            else:
                os.environ["AUTO_ARCHIVE_DAYS"] = original


if __name__ == "__main__":
    unittest.main(verbosity=2)
