"""Focused tests for the anonymized-account reactivation guard (Privacy 2B-5).

An anonymized (deleted) account is permanently closed: it can never sign in, have
a token refreshed, resolve through the auth dependency, or be unbanned - even if
its ban flags were cleared by another administrative action. Ordinary banned
accounts stay fully bannable/unbannable, and new registration is untouched.

No database is used: ``db`` is a scripted fake and the routers/deps are imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_anonymized_account_reactivation_guard.py
"""

import asyncio
import sys
import types
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from app import auth, deps, models, schemas  # noqa: E402
from app.routers import users, moderation  # noqa: E402

GOOD_PASSWORD = "Str0ngPass1!"
PASSWORD_HASH = auth.get_password_hash(GOOD_PASSWORD)


class FakeRequest:
    def __init__(self, ip="203.0.113.9"):
        self.headers = {"user-agent": "pytest"}
        self.client = types.SimpleNamespace(host=ip)

    async def form(self):
        return {}


class FakeQuery:
    def __init__(self, user):
        self._user = user

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._user

    def all(self):
        return [self._user] if self._user is not None else []


class FakeDb:
    def __init__(self, user=None):
        self._user = user
        self.added = []
        self.commits = 0

    def query(self, *args, **kwargs):
        return FakeQuery(self._user)

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        pass


def make_user(**overrides):
    data = {
        "id": 1,
        "email": "user@example.com",
        "hashed_password": PASSWORD_HASH,
        "role": models.UserRole.USER,
        "agency_id": None,
        "is_banned": False,
        "banned_until": None,
        "banned_reason": None,
        "is_email_verified": True,
        "is_phone_verified": True,
        "is_verified": True,
        "auth_provider": "email",
        "last_login_at": None,
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


def anonymized_user(uid=42, **overrides):
    """A scrubbed account (synthetic email + deleted marker)."""
    data = dict(
        id=uid,
        email=f"deleted+{uid}@example.invalid",
        hashed_password=PASSWORD_HASH,
        role=models.UserRole.USER,
        agency_id=None,
        is_banned=True,
        banned_until=None,
        banned_reason="deleted",
        is_email_verified=False,
        is_phone_verified=False,
        is_verified=False,
        auth_provider="email",
        last_login_at=None,
    )
    data.update(overrides)
    return types.SimpleNamespace(**data)


def admin():
    return types.SimpleNamespace(id=1, role=models.UserRole.ADMIN)


def run_login(user, password=GOOD_PASSWORD, db=None):
    form = types.SimpleNamespace(username=user.email, password=password)
    return asyncio.run(users.login(FakeRequest(), form, db if db is not None else FakeDb(user)))


class AttemptStateReset(unittest.TestCase):
    def setUp(self):
        users._attempt_windows.clear()
        users._attempt_lockouts.clear()
        users._attempt_strikes.clear()


class LoginGuardTests(AttemptStateReset):
    def test_anonymized_account_cannot_log_in(self):
        with self.assertRaises(HTTPException) as ctx:
            run_login(anonymized_user())
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Account is closed")

    def test_anonymized_account_rejected_even_with_ban_flags_cleared(self):
        user = anonymized_user(is_banned=False, banned_reason=None)
        with self.assertRaises(HTTPException) as ctx:
            run_login(user)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Account is closed")

    def test_no_token_is_issued_for_anonymized_account(self):
        with patch.object(users, "_issue_access_token_for_user") as issuer:
            with self.assertRaises(HTTPException):
                run_login(anonymized_user())
        issuer.assert_not_called()

    def test_normal_unbanned_user_can_still_log_in(self):
        user = make_user()
        with patch.object(
            users, "_issue_access_token_for_user", return_value={"access_token": "t"}
        ) as issuer:
            result = run_login(user, db=FakeDb(user))
        self.assertEqual(result, {"access_token": "t"})
        issuer.assert_called_once()


class RefreshGuardTests(AttemptStateReset):
    def test_anonymized_account_cannot_refresh(self):
        user = anonymized_user()
        with patch.object(users, "_issue_access_token_for_user") as issuer:
            with self.assertRaises(HTTPException) as ctx:
                users.refresh_access_token(
                    FakeRequest(), user, {"sid": "s1"}, FakeDb(user)
                )
        self.assertEqual(ctx.exception.status_code, 403)
        issuer.assert_not_called()

    def test_anonymized_account_cannot_refresh_even_with_ban_flags_cleared(self):
        user = anonymized_user(is_banned=False, banned_reason=None)
        with patch.object(users, "_issue_access_token_for_user") as issuer:
            with self.assertRaises(HTTPException) as ctx:
                users.refresh_access_token(
                    FakeRequest(), user, {"sid": "s1"}, FakeDb(user)
                )
        self.assertEqual(ctx.exception.status_code, 403)
        issuer.assert_not_called()


class DepsResolutionTests(unittest.TestCase):
    class DepsFakeDb(FakeDb):
        def __init__(self, user, session=None):
            super().__init__(user)
            self._session = session

        def query(self, entity, *args, **kwargs):
            if entity is models.UserSession:
                return FakeQuery(self._session)
            return FakeQuery(self._user)

    def test_load_user_rejects_anonymized_even_with_ban_fields_cleared(self):
        user = anonymized_user(is_banned=False, banned_reason=None)
        session = types.SimpleNamespace(
            user_id=user.id, session_id="s1", revoked_at=None, expires_at=None
        )
        payload = {"sub": user.email, "sid": "s1", "role": "user"}
        with self.assertRaises(HTTPException) as ctx:
            deps._load_user_from_payload(payload, self.DepsFakeDb(user, session))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_normal_authenticated_session_still_resolves(self):
        user = make_user()
        session = types.SimpleNamespace(
            user_id=user.id, session_id="s1", revoked_at=None, expires_at=None
        )
        payload = {"sub": user.email, "sid": "s1", "role": "user"}
        self.assertIs(
            deps._load_user_from_payload(payload, self.DepsFakeDb(user, session)), user
        )

    def test_optional_auth_degrades_to_none_for_anonymized(self):
        user = anonymized_user(is_banned=False, banned_reason=None)
        session = types.SimpleNamespace(
            user_id=user.id, session_id="s1", revoked_at=None, expires_at=None
        )
        token = auth.create_access_token(
            {"sub": user.email, "sid": "s1", "role": "user"}, timedelta(minutes=30)
        )
        self.assertIsNone(deps.get_optional_user(token, self.DepsFakeDb(user, session)))


class UnbanGuardTests(unittest.TestCase):
    def test_unban_rejects_anonymized_account_without_touching_markers(self):
        target = anonymized_user(uid=77)
        db = FakeDb(target)
        with self.assertRaises(HTTPException) as ctx:
            moderation.unban_user(user_id=77, user=admin(), db=db)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertTrue(target.is_banned, "ban flag must be preserved")
        self.assertEqual(target.banned_reason, "deleted", "marker must be preserved")
        self.assertEqual(db.commits, 0, "nothing may be committed")
        self.assertEqual(db.added, [], "no moderation log may be written")

    def test_ordinary_banned_user_can_still_be_unbanned(self):
        target = make_user(id=88, is_banned=True, banned_reason="spam")
        db = FakeDb(target)
        result = moderation.unban_user(user_id=88, user=admin(), db=db)
        self.assertEqual(result, {"message": "unbanned"})
        self.assertFalse(target.is_banned)
        self.assertIsNone(target.banned_reason)
        self.assertEqual(db.commits, 1)


class RegistrationUnaffectedTests(unittest.TestCase):
    def test_new_registration_still_creates_an_account(self):
        body = schemas.UserCreate(
            email="newbie@example.com", password=GOOD_PASSWORD, full_name="Newbie"
        )
        db = FakeDb(user=None)
        with patch.object(users, "_send_email_or_raise"):
            created = users.register(body, db)
        self.assertEqual(created.email, "newbie@example.com")
        self.assertEqual(db.commits, 1)


if __name__ == "__main__":
    unittest.main()
