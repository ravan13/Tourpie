"""Focused tests for session revocation during account anonymization (Privacy 2B-4).

``admin_delete_user`` soft-deletes an account. Phase 2B-4 additionally revokes
every *active* ``UserSession`` of the deleted user, in the same transaction as the
profile scrub, so a token minted before deletion cannot keep authenticating
through its `sid` until JWT expiry.

These tests pin:
  * active sessions of the deleted user are revoked,
  * already-revoked sessions keep their original timestamp,
  * other users' sessions are untouched,
  * deletion with no sessions still succeeds,
  * session validation rejects a revoked session / pre-deletion token,
  * an ordinary moderation ban does not touch sessions.

No database is used: ``db`` is a scripted fake and the routers/deps are imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_admin_delete_user_session_revocation.py
"""

import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from app import auth, deps, models, privacy  # noqa: E402
from app.routers import users, moderation  # noqa: E402


class FakeQuery:
    """Chainable query stub; accepts a row, ``None`` or a list of rows."""

    def __init__(self, rows):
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


class FakeDb:
    """Scripted session mirroring the query the router performs.

    ``User`` queries: the first returns the target row, later ones (the email
    collision probe) return nothing. The ``UserSession`` query mirrors the
    ``user_id == target.id AND revoked_at IS NULL`` filter the router applies, so
    only the target's still-active sessions are handed back.
    """

    def __init__(self, target, sessions=()):
        self._target = target
        self._sessions = list(sessions)
        self._user_queries = 0
        self.added = []
        self.commits = 0

    def query(self, entity, *args, **kwargs):
        if entity is models.UserSession:
            active = [
                s
                for s in self._sessions
                if getattr(s, "revoked_at", None) is None
                and getattr(s, "user_id", None) == self._target.id
            ]
            return FakeQuery(active)
        self._user_queries += 1
        return FakeQuery([self._target] if self._user_queries == 1 else [])

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1


def make_target_user(uid=100):
    return types.SimpleNamespace(
        id=uid,
        role=models.UserRole.USER,
        email="ann@example.com",
        full_name="Ann Lee",
        avatar_url=None,
        phone_number=None,
        country=None,
        preferred_destinations=None,
        budget_range=None,
        travel_style=None,
        interests=None,
        onboarding_completed=True,
        is_verified=True,
        is_email_verified=True,
        is_phone_verified=True,
        hashed_password="original-hash",
        is_banned=False,
        banned_until=None,
        banned_reason=None,
    )


def make_session(sid, user_id=100, revoked_at=None):
    return types.SimpleNamespace(
        id=sid, session_id=sid, user_id=user_id, revoked_at=revoked_at, expires_at=None
    )


def admin():
    return types.SimpleNamespace(id=1, role=models.UserRole.ADMIN)


def delete(uid=100, sessions=()):
    target = make_target_user(uid)
    db = FakeDb(target, sessions)
    result = users.admin_delete_user(user_id=uid, current_user=admin(), db=db)
    return target, db, result


class SessionRevocationOnDeleteTests(unittest.TestCase):
    def test_all_active_sessions_are_revoked(self):
        s1 = make_session("s1")
        s2 = make_session("s2")
        _, db, result = delete(sessions=[s1, s2])

        self.assertEqual(result, {"message": "deleted"})
        self.assertIsNotNone(s1.revoked_at)
        self.assertIsNotNone(s2.revoked_at)
        self.assertEqual(s1.revoked_at, s2.revoked_at, "one shared revocation timestamp")
        self.assertEqual(db.commits, 1, "anonymization + revocation commit atomically")

    def test_previously_revoked_session_keeps_original_timestamp(self):
        old = datetime.now(timezone.utc) - timedelta(days=3)
        already = make_session("old", revoked_at=old)
        active = make_session("live")
        _, _, _ = delete(sessions=[already, active])

        self.assertEqual(already.revoked_at, old, "original revocation timestamp preserved")
        self.assertIsNotNone(active.revoked_at)
        self.assertNotEqual(active.revoked_at, old)

    def test_other_users_sessions_are_untouched(self):
        mine = make_session("mine", user_id=100)
        theirs = make_session("theirs", user_id=999)
        _, _, _ = delete(uid=100, sessions=[mine, theirs])

        self.assertIsNotNone(mine.revoked_at)
        self.assertIsNone(theirs.revoked_at, "another user's session must not be revoked")

    def test_deletion_with_no_sessions_succeeds(self):
        target, db, result = delete(sessions=[])

        self.assertEqual(result, {"message": "deleted"})
        self.assertEqual(db.commits, 1)
        self.assertTrue(target.is_banned)
        self.assertEqual(target.banned_reason, "deleted")


class PreDeletionSessionRejectionTests(unittest.TestCase):
    """A revoked session / pre-deletion token is rejected by the auth dependency."""

    class DepsFakeDb:
        def __init__(self, user, session):
            self._user = user
            self._session = session

        def query(self, entity, *args, **kwargs):
            if entity is models.UserSession:
                if self._session is not None and self._session.revoked_at is not None:
                    return FakeQuery(None)  # mirrors `revoked_at IS NULL`
                return FakeQuery(self._session)
            return FakeQuery(self._user)

        def commit(self):
            pass

    def test_session_revoked_by_deletion_is_rejected(self):
        user = types.SimpleNamespace(
            id=100,
            email="deleted+100@example.invalid",
            role=models.UserRole.USER,
            is_banned=True,
            banned_until=None,
            banned_reason="deleted",
        )
        session = make_session("s1", revoked_at=datetime.now(timezone.utc))
        payload = {"sub": user.email, "sid": "s1", "role": "user"}

        with self.assertRaises(HTTPException) as ctx:
            deps._load_user_from_payload(payload, self.DepsFakeDb(user, session))
        self.assertEqual(ctx.exception.status_code, 401)

    def test_pre_deletion_identity_token_no_longer_resolves(self):
        # The token carries the original email; after anonymization the row's email
        # was rewritten, so the subject no longer matches any user.
        payload = {"sub": "ann@example.com", "sid": "s1", "role": "user"}
        with self.assertRaises(HTTPException) as ctx:
            deps._load_user_from_payload(payload, self.DepsFakeDb(None, None))
        self.assertEqual(ctx.exception.status_code, 401)

    def test_optional_auth_degrades_to_none_for_revoked_session(self):
        user = types.SimpleNamespace(
            id=100,
            email="ann@example.com",
            role=models.UserRole.USER,
            is_banned=False,
            banned_until=None,
            banned_reason=None,
        )
        session = make_session("s1", revoked_at=datetime.now(timezone.utc))
        token = auth.create_access_token(
            {"sub": "ann@example.com", "sid": "s1", "role": "user"}, timedelta(minutes=30)
        )
        self.assertIsNone(deps.get_optional_user(token, self.DepsFakeDb(user, session)))


class OrdinaryBanDoesNotRevokeSessionsTests(unittest.TestCase):
    class BanFakeDb:
        def __init__(self, target):
            self._target = target
            self.added = []
            self.commits = 0

        def query(self, entity, *args, **kwargs):
            if entity is models.UserSession:
                raise AssertionError("an ordinary ban must not touch sessions")
            return FakeQuery([self._target])

        def add(self, obj):
            self.added.append(obj)

        def commit(self):
            self.commits += 1

    def test_moderation_ban_leaves_sessions_alone(self):
        target = make_target_user(200)
        db = self.BanFakeDb(target)
        body = types.SimpleNamespace(duration_days=7, reason="spam")

        result = moderation.ban_user(user_id=200, body=body, user=admin(), db=db)

        self.assertEqual(result, {"message": "banned"})
        self.assertTrue(target.is_banned)
        self.assertEqual(db.commits, 1)
        self.assertFalse(privacy.is_anonymized_user(target))


if __name__ == "__main__":
    unittest.main()
