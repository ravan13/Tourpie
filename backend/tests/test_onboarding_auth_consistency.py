"""Focused tests for onboarding authentication consistency (Privacy 2B-5 addendum).

``POST /users/onboarding`` now resolves the caller through the shared
``get_current_user`` dependency instead of manually decoding the access token and
looking the account up by email. These tests pin the resulting contract:

  * a normal authenticated user can still complete onboarding;
  * an anonymized (deleted) account is rejected, even with a still-valid session;
  * a revoked session is rejected;
  * an ordinary banned account is rejected;
  * an expired token is rejected;
  * a token whose subject no longer resolves to a user is rejected.

No database is used: ``db`` is a scripted fake and the router/deps are imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_onboarding_auth_consistency.py
"""

import json
import sys
import types
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from app import auth, deps, models, schemas  # noqa: E402
from app.routers import users  # noqa: E402

PASSWORD_HASH = auth.get_password_hash("Str0ngPass1")


class FakeRequest:
    def __init__(self, ip="203.0.113.9"):
        self.headers = {"user-agent": "pytest"}
        self.client = types.SimpleNamespace(host=ip)


class FakeQuery:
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


class FakeDb:
    """Minimal session fake: returns a scripted ``User`` and ``UserSession``.

    A ``session=None`` stands in for "the filtered query matched nothing", i.e. a
    revoked/absent session, since ``_load_user_from_payload`` only selects
    sessions whose ``revoked_at`` is NULL.
    """

    def __init__(self, user=None, session=None):
        self._user = user
        self._session = session
        self.commits = 0

    def query(self, entity, *args, **kwargs):
        if entity is models.UserSession:
            return FakeQuery(self._session)
        return FakeQuery(self._user)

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
        "is_banned": False,
        "banned_until": None,
        "banned_reason": None,
        "is_email_verified": True,
        "is_phone_verified": True,
        "is_verified": True,
        "onboarding_completed": False,
        "preferred_destinations": None,
        "budget_range": None,
        "travel_style": None,
        "interests": None,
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
        is_banned=True,
        banned_until=None,
        banned_reason="deleted",
        is_email_verified=False,
        is_phone_verified=False,
        is_verified=False,
        onboarding_completed=False,
        preferred_destinations=None,
        budget_range=None,
        travel_style=None,
        interests=None,
    )
    data.update(overrides)
    return types.SimpleNamespace(**data)


def active_session(user, sid="s1"):
    return types.SimpleNamespace(user_id=user.id, session_id=sid, revoked_at=None, expires_at=None)


def make_token(user, sid="s1", minutes=30):
    return auth.create_access_token(
        {"sub": user.email, "sid": sid, "role": "user"}, timedelta(minutes=minutes)
    )


def onboarding_body():
    return schemas.UserOnboarding(
        preferred_destinations=["Japan"],
        budget_range="$500-$1500",
        travel_style="relax",
        interests=["food"],
    )


def run_onboarding(token, db, body=None):
    """Mirror FastAPI's resolution: resolve the caller, then run the endpoint.

    ``get_current_user`` is invoked first exactly as the dependency graph would;
    if it raises, the endpoint body is never reached.
    """
    current_user = deps.get_current_user(FakeRequest(), token, db)
    return users.onboarding(body if body is not None else onboarding_body(), current_user, db)


class OnboardingAuthTests(unittest.TestCase):
    def test_normal_user_can_still_complete_onboarding(self):
        user = make_user()
        db = FakeDb(user, active_session(user))
        token = make_token(user, "s1")

        result = run_onboarding(token, db)

        self.assertIs(result, user)
        self.assertEqual(user.preferred_destinations, json.dumps(["Japan"]))
        self.assertEqual(user.budget_range, "$500-$1500")
        self.assertEqual(user.travel_style, "relax")
        self.assertEqual(user.interests, json.dumps(["food"]))
        self.assertTrue(user.onboarding_completed)
        self.assertEqual(db.commits, 1)

    def test_anonymized_user_rejected_with_still_valid_session(self):
        # ban markers cleared so only the anonymization guard can stop it
        user = anonymized_user(is_banned=False, banned_reason=None)
        db = FakeDb(user, active_session(user))
        token = make_token(user, "s1")

        with self.assertRaises(HTTPException) as ctx:
            run_onboarding(token, db)

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Account is closed")
        self.assertEqual(db.commits, 0)

    def test_anonymized_user_old_token_with_revoked_session_rejected(self):
        user = anonymized_user()
        db = FakeDb(user, session=None)  # revoked sessions are excluded by the query
        token = make_token(user, "s1")

        with self.assertRaises(HTTPException) as ctx:
            run_onboarding(token, db)

        self.assertEqual(ctx.exception.status_code, 401)

    def test_revoked_session_is_rejected(self):
        user = make_user()
        db = FakeDb(user, session=None)
        token = make_token(user, "s1")

        with self.assertRaises(HTTPException) as ctx:
            run_onboarding(token, db)

        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(ctx.exception.detail, "Invalid token")

    def test_ordinary_banned_user_is_rejected(self):
        user = make_user(is_banned=True, banned_reason="spam", banned_until=None)
        db = FakeDb(user, active_session(user))
        token = make_token(user, "s1")

        with self.assertRaises(HTTPException) as ctx:
            run_onboarding(token, db)

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Account restricted")

    def test_expired_token_is_rejected(self):
        user = make_user()
        db = FakeDb(user, active_session(user))
        token = make_token(user, "s1", minutes=-5)

        with self.assertRaises(HTTPException) as ctx:
            run_onboarding(token, db)

        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(ctx.exception.detail, "Invalid token")

    def test_missing_user_cannot_be_resolved(self):
        db = FakeDb(user=None, session=None)
        token = auth.create_access_token(
            {"sub": "ghost@example.com", "sid": "s1", "role": "user"}, timedelta(minutes=30)
        )

        with self.assertRaises(HTTPException) as ctx:
            run_onboarding(token, db)

        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(ctx.exception.detail, "User not found")


if __name__ == "__main__":
    unittest.main()
