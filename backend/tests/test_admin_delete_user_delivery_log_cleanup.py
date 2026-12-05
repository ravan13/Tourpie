"""Focused tests for authentication delivery-log PII cleanup during account
anonymization (Privacy Phase 2B-6c-1).

``admin_delete_user`` soft-deletes an account. Phase 2B-6c-1 additionally scrubs
the PII retained in ``AuthDeliveryLog`` rows that belong to the anonymized user:

  * ``recipient`` (the real email / phone the message was sent to) is replaced
    with ``"[REDACTED]"``;
  * ``error`` (which may echo provider-side detail) is set to ``None``.

The operational history is preserved (the record stays, and ``user_id``,
``channel``, ``purpose``, ``provider``, ``status`` and ``created_at`` are
untouched). Selection is strictly scoped to the target ``user_id``, so other
users' rows and rows with a ``user_id`` of ``None`` are left alone. The scrub
participates in the existing anonymization transaction (a single commit).

No database is used: ``db`` is a scripted fake and the routers are imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_admin_delete_user_delivery_log_cleanup.py
"""

import sys
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models  # noqa: E402
from app.routers import users  # noqa: E402


def _now():
    return datetime.now(timezone.utc)


class FakeQuery:
    """Chainable query stub; accepts a row, ``None`` or a list of rows."""

    def __init__(self, rows=None):
        if rows is None:
            self._rows = []
        elif isinstance(rows, list):
            self._rows = rows
        else:
            self._rows = [rows]

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


def _filtered_user_id(clause):
    """Return the compared user id if ``clause`` filters ``AuthDeliveryLog.user_id``.

    The implementation scopes the scrub with
    ``models.AuthDeliveryLog.user_id == user.id``. Recovering the id from the
    captured clause lets the fake faithfully emulate the database filter, so a
    missing/incorrect filter would surface as other users' rows being mutated.
    """
    left = getattr(clause, "left", None)
    if getattr(left, "name", None) != "user_id":
        return None
    table = getattr(left, "table", None)
    if getattr(table, "name", None) != models.AuthDeliveryLog.__tablename__:
        return None
    return getattr(getattr(clause, "right", None), "value", None)


class LogQuery(FakeQuery):
    """Query stub for ``AuthDeliveryLog`` that honours the captured filter."""

    def __init__(self, logs):
        super().__init__(list(logs))
        self._logs = list(logs)
        self._clauses = []

    def filter(self, *clauses, **kwargs):
        self._clauses.extend(clauses)
        return self

    def all(self):
        matched = list(self._logs)
        for clause in self._clauses:
            uid = _filtered_user_id(clause)
            if uid is not None:
                matched = [row for row in matched if getattr(row, "user_id", None) == uid]
        return matched


class DeleteFakeDb:
    """Session fake mirroring the queries ``admin_delete_user`` performs."""

    def __init__(self, target, sessions=(), logs=()):
        self._target = target
        self._sessions = list(sessions)
        self._logs = list(logs)
        self._user_queries = 0
        self.added = []
        self.commits = 0
        self.delivery_queries = 0

    def query(self, entity, *args, **kwargs):
        if entity is models.UserSession:
            active = [
                s
                for s in self._sessions
                if getattr(s, "revoked_at", None) is None
                and getattr(s, "user_id", None) == self._target.id
            ]
            return FakeQuery(active)
        if entity is models.AuthDeliveryLog:
            self.delivery_queries += 1
            return LogQuery(self._logs)
        self._user_queries += 1
        return FakeQuery([self._target] if self._user_queries == 1 else [])

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        pass


class RecordingDb:
    """Minimal session fake capturing ``_record_delivery`` writes."""

    def __init__(self):
        self.added = []
        self.commits = 0

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def deletable_user(uid=100, *, email="ann@example.com"):
    """A minimal account carrying the fields ``admin_delete_user`` touches."""
    return types.SimpleNamespace(id=uid, role=models.UserRole.USER, email=email)


def admin():
    return types.SimpleNamespace(id=1, role=models.UserRole.ADMIN)


def delivery_log(
    log_id,
    user_id,
    *,
    channel="email",
    purpose="register_verify_email",
    recipient="ann@example.com",
    provider="smtp",
    status="sent",
    error=None,
    created_at=None,
):
    return types.SimpleNamespace(
        id=log_id,
        user_id=user_id,
        channel=channel,
        purpose=purpose,
        recipient=recipient,
        provider=provider,
        status=status,
        error=error,
        created_at=created_at or _now(),
    )


class DeliveryLogPiiCleanupTests(unittest.TestCase):
    """``admin_delete_user`` scrubs the anonymized user's delivery logs."""

    def _run_delete(self, uid=100, logs=(), sessions=()):
        target = deletable_user(uid)
        db = DeleteFakeDb(target, sessions=sessions, logs=logs)
        result = users.admin_delete_user(user_id=uid, current_user=admin(), db=db)
        return target, db, result

    def test_target_recipients_are_redacted(self):
        logs = [
            delivery_log(1, 100, recipient="ann@example.com"),
            delivery_log(2, 100, channel="sms", purpose="register_verify_phone",
                         recipient="+15551234567"),
        ]
        self._run_delete(uid=100, logs=logs)
        for row in logs:
            self.assertEqual(row.recipient, "[REDACTED]")

    def test_target_error_fields_are_none(self):
        logs = [
            delivery_log(1, 100, status="failed", error="smtp 550 mailbox unavailable"),
            delivery_log(2, 100, status="failed", error="twilio: unverified number"),
        ]
        self._run_delete(uid=100, logs=logs)
        for row in logs:
            self.assertIsNone(row.error)

    def test_preserved_fields_are_unchanged(self):
        created = _now()
        row = delivery_log(
            1, 100, channel="sms", purpose="password_reset_sms",
            recipient="+15551234567", provider="twilio", status="sent",
            error="boom", created_at=created,
        )
        self._run_delete(uid=100, logs=[row])

        self.assertEqual(row.user_id, 100)
        self.assertEqual(row.channel, "sms")
        self.assertEqual(row.purpose, "password_reset_sms")
        self.assertEqual(row.provider, "twilio")
        self.assertEqual(row.status, "sent")
        self.assertEqual(row.created_at, created)
        # Only these two fields may change.
        self.assertEqual(row.recipient, "[REDACTED]")
        self.assertIsNone(row.error)

    def test_other_users_records_are_unchanged(self):
        mine = delivery_log(1, 100, recipient="ann@example.com", error="boom")
        theirs = delivery_log(2, 999, recipient="bob@example.com", error="kaboom")
        self._run_delete(uid=100, logs=[mine, theirs])

        self.assertEqual(mine.recipient, "[REDACTED]")
        self.assertEqual(theirs.recipient, "bob@example.com")
        self.assertEqual(theirs.error, "kaboom")

    def test_null_user_id_records_are_unchanged(self):
        mine = delivery_log(1, 100, recipient="ann@example.com", error="boom")
        orphan = delivery_log(2, None, recipient="unknown@example.com", error="nah")
        self._run_delete(uid=100, logs=[mine, orphan])

        self.assertEqual(orphan.recipient, "unknown@example.com")
        self.assertEqual(orphan.error, "nah")

    def test_record_count_unchanged(self):
        logs = [
            delivery_log(1, 100),
            delivery_log(2, 999),
            delivery_log(3, None),
        ]
        _, db, _ = self._run_delete(uid=100, logs=logs)
        self.assertEqual(len(logs), 3)
        self.assertEqual(db.delivery_queries, 1, "delivery logs must be queried once")
        self.assertEqual(db.added, [], "no records may be created or deleted")

    def test_repeated_anonymization_is_idempotent(self):
        logs = [
            delivery_log(1, 100, recipient="ann@example.com", error="boom"),
        ]
        target = deletable_user(100)
        # Each invocation runs in its own session; both share the log rows.
        first = DeleteFakeDb(target, logs=logs)
        users.admin_delete_user(user_id=100, current_user=admin(), db=first)
        second = DeleteFakeDb(target, logs=logs)
        users.admin_delete_user(user_id=100, current_user=admin(), db=second)

        self.assertEqual(logs[0].recipient, "[REDACTED]")
        self.assertIsNone(logs[0].error)
        self.assertEqual(first.commits, 1)
        self.assertEqual(second.commits, 1)

    def test_single_commit_and_session_revocation_intact(self):
        session = types.SimpleNamespace(user_id=100, revoked_at=None)
        target, db, result = self._run_delete(uid=100, sessions=[session])

        self.assertEqual(result, {"message": "deleted"})
        self.assertEqual(db.commits, 1, "the scrub must not add its own commit")
        self.assertIsNotNone(session.revoked_at)
        self.assertTrue(target.is_banned)
        self.assertEqual(target.banned_reason, "deleted")
        self.assertEqual(target.email, "deleted+100@example.invalid")


class NormalDeliveryLoggingTests(unittest.TestCase):
    """``_record_delivery`` keeps storing the real recipient for live users."""

    def test_record_delivery_stores_real_recipient(self):
        db = RecordingDb()
        users._record_delivery(
            db, 5, "email", "register_verify_email", "bob@example.com", "sent", "smtp"
        )

        self.assertEqual(len(db.added), 1)
        row = db.added[0]
        self.assertIsInstance(row, models.AuthDeliveryLog)
        self.assertEqual(row.recipient, "bob@example.com")
        self.assertIsNone(row.error)
        self.assertEqual(row.user_id, 5)
        self.assertEqual(db.commits, 1)

    def test_record_delivery_stores_failure_error(self):
        db = RecordingDb()
        users._record_delivery(
            db, 5, "email", "register_verify_email", "bob@example.com", "failed", None,
            "smtp 550",
        )

        row = db.added[0]
        self.assertEqual(row.recipient, "bob@example.com")
        self.assertEqual(row.error, "smtp 550")


if __name__ == "__main__":
    unittest.main()
