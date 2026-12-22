"""Focused tests for authentication-artifact cleanup during account anonymization
(Privacy Phase 2B-6a).

``admin_delete_user`` soft-deletes an account. Phase 2B-6a additionally clears
every outstanding authentication / verification artifact on the row so a
credential issued before deletion can no longer act on the anonymized account:

  * ``confirm_email_change`` resolves the account by ``email_change_token_hash``
    and, with ``pending_email`` still present, could restore the real email and
    mint a new access token;
  * ``verify_email_link`` resolves by ``email_verification_token_hash`` and could
    mutate the closed account's verification state.

Both endpoints resolve via ``_find_user_by_hashed_token`` (unchanged in this
task), so clearing the stored hashes is what neutralizes the retained links.
Outstanding OTP codes, password-reset codes and rate-limit counters are reset too.

These tests pin both the scrubbing contract and that normal (non-anonymized)
users can still verify email, change email, verify phone and reset a password.

No database is used: ``db`` is a scripted fake and the routers are imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_admin_delete_user_auth_artifact_cleanup.py
"""

import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from app import auth, models, privacy, schemas  # noqa: E402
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


class AllOnlyQuery(FakeQuery):
    """``.all()`` returns the rows while ``.first()`` is always empty.

    ``_find_user_by_hashed_token`` reads through ``.all()``; the email-collision
    probes in the endpoints read through ``.first()``. Serving them separately
    lets a token lookup succeed without the collision probe tripping.
    """

    def first(self):
        return None


class FakeRequest:
    def __init__(self, ip="203.0.113.9", ua="pytest"):
        self.headers = {"user-agent": ua}
        if ip:
            self.headers["x-forwarded-for"] = ip
        self.client = types.SimpleNamespace(host=ip)


def artifact_user(uid=100, *, email="ann@example.com"):
    """A regular account with every authentication artifact populated."""
    return types.SimpleNamespace(
        id=uid,
        role=models.UserRole.USER,
        email=email,
        full_name="Ann Lee",
        avatar_url=None,
        phone_number="+15551234567",
        country=None,
        preferred_destinations=None,
        budget_range=None,
        travel_style=None,
        interests=None,
        onboarding_completed=True,
        is_verified=True,
        is_email_verified=True,
        is_phone_verified=True,
        hashed_password=auth.get_password_hash("OldPass1"),
        is_banned=False,
        banned_until=None,
        banned_reason=None,
        auth_provider="email",
        agency_id=None,
        # email verification artifacts
        verification_code="123456",
        verification_code_hash=auth.get_password_hash("123456"),
        verification_expires_at=_now() + timedelta(minutes=10),
        verification_sent_at=_now(),
        verification_rate_window_start=_now(),
        verification_rate_count=3,
        email_verification_token_hash=auth.get_password_hash("verify-link-token"),
        email_verification_token_expires_at=_now() + timedelta(hours=1),
        # phone verification artifacts
        phone_verification_code_hash=auth.get_password_hash("654321"),
        phone_verification_expires_at=_now() + timedelta(minutes=10),
        phone_verification_sent_at=_now(),
        phone_verification_rate_window_start=_now(),
        phone_verification_rate_count=2,
        # email change artifacts
        pending_email="new@example.com",
        email_change_token_hash=auth.get_password_hash("change-link-token"),
        email_change_token_expires_at=_now() + timedelta(hours=1),
        email_change_sent_at=_now(),
        email_change_rate_window_start=_now(),
        email_change_rate_count=1,
        # password reset artifacts
        password_reset_token_hash=auth.get_password_hash("reset-code"),
        password_reset_expires_at=_now() + timedelta(minutes=15),
        password_reset_sent_at=_now(),
        password_reset_rate_window_start=_now(),
        password_reset_rate_count=4,
    )


def admin():
    return types.SimpleNamespace(id=1, role=models.UserRole.ADMIN)


# Fields that must be set to ``None`` on anonymization.
NULLABLE_ARTIFACT_FIELDS = [
    "verification_code",
    "verification_code_hash",
    "verification_expires_at",
    "verification_sent_at",
    "verification_rate_window_start",
    "email_verification_token_hash",
    "email_verification_token_expires_at",
    "phone_verification_code_hash",
    "phone_verification_expires_at",
    "phone_verification_sent_at",
    "phone_verification_rate_window_start",
    "pending_email",
    "email_change_token_hash",
    "email_change_token_expires_at",
    "email_change_sent_at",
    "email_change_rate_window_start",
    "password_reset_token_hash",
    "password_reset_expires_at",
    "password_reset_sent_at",
    "password_reset_rate_window_start",
]

# Numeric counters that must be reset to ``0``.
COUNTER_ARTIFACT_FIELDS = [
    "verification_rate_count",
    "phone_verification_rate_count",
    "email_change_rate_count",
    "password_reset_rate_count",
]


class DeletionFakeDb:
    """Session fake mirroring the queries ``admin_delete_user`` performs."""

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

    def refresh(self, obj):
        pass


class TokenLookupDb:
    """Session fake for the token-hash endpoints.

    ``User`` and ``UserSession`` queries expose rows through ``.all()`` only
    (``_find_user_by_hashed_token``), while ``.first()`` stays empty so the
    email-collision probes and the existing-session probe never trip.
    """

    def __init__(self, users=(), sessions=()):
        self._users = list(users)
        self._sessions = list(sessions)
        self.added = []
        self.commits = 0

    def query(self, entity, *args, **kwargs):
        if entity is models.UserSession:
            return AllOnlyQuery(self._sessions)
        return AllOnlyQuery(self._users)

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        pass


class FirstLookupDb:
    """Session fake returning one scripted user for ``.first()`` / ``.all()``."""

    def __init__(self, user, sessions=()):
        self._user = user
        self._sessions = list(sessions)
        self.added = []
        self.commits = 0

    def query(self, entity, *args, **kwargs):
        if entity is models.UserSession:
            return FakeQuery(self._sessions)
        return FakeQuery([self._user])

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        pass


def delete_account(uid=100):
    target = artifact_user(uid)
    db = DeletionFakeDb(target)
    result = users.admin_delete_user(user_id=uid, current_user=admin(), db=db)
    return target, db, result


class AuthArtifactCleanupTests(unittest.TestCase):
    """`admin_delete_user` clears every outstanding auth/verification artifact."""

    def test_nullable_artifacts_are_cleared(self):
        target, _, _ = delete_account()
        for field in NULLABLE_ARTIFACT_FIELDS:
            self.assertIsNone(getattr(target, field), f"{field} must be cleared")

    def test_rate_counters_are_reset_to_zero(self):
        target, _, _ = delete_account()
        for field in COUNTER_ARTIFACT_FIELDS:
            self.assertEqual(getattr(target, field), 0, f"{field} must reset to 0")

    def test_email_stays_synthetic_and_pending_email_is_none(self):
        target, _, _ = delete_account()
        self.assertEqual(target.email, "deleted+100@example.invalid")
        self.assertIsNone(target.pending_email)
        self.assertTrue(privacy.is_anonymized_user(target))

    def test_account_is_still_flagged_deleted(self):
        target, db, result = delete_account()
        self.assertEqual(result, {"message": "deleted"})
        self.assertTrue(target.is_banned)
        self.assertEqual(target.banned_reason, "deleted")
        self.assertEqual(db.commits, 1)


class RetainedLinkCannotActTests(unittest.TestCase):
    """A link token issued before deletion no longer acts on the closed account.

    The endpoints are ``_find_user_by_hashed_token``-based; with the stored hash
    cleared, the lookup finds nothing and both endpoints answer 400.
    """

    def test_verification_link_cannot_mutate_anonymized_account(self):
        target, _, _ = delete_account()
        db = TokenLookupDb(users=[target])

        with self.assertRaises(HTTPException) as ctx:
            users.verify_email_link(token="verify-link-token", db=db)

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertFalse(getattr(target, "is_email_verified", False))
        self.assertEqual(db.added, [])
        self.assertEqual(db.commits, 0)

    def test_email_change_link_cannot_restore_real_email(self):
        target, _, _ = delete_account()
        before_email = target.email
        db = TokenLookupDb(users=[target])

        with self.assertRaises(HTTPException) as ctx:
            users.confirm_email_change(request=FakeRequest(), token="change-link-token", db=db)

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(target.email, before_email)
        self.assertEqual(target.email, "deleted+100@example.invalid")
        self.assertIsNone(target.pending_email)
        # Neither a refreshed email nor a new session / access token is issued.
        self.assertEqual(db.added, [], "no UserSession may be created")
        self.assertEqual(db.commits, 0)


class NormalFlowsStillWorkTests(unittest.TestCase):
    """Non-anonymized users keep their verification / change / reset flows."""

    def test_email_verification_link_still_verifies(self):
        user = artifact_user(200)
        user.is_email_verified = False
        token = "fresh-verify-token"
        user.email_verification_token_hash = auth.get_password_hash(token)
        user.email_verification_token_expires_at = _now() + timedelta(hours=1)
        db = TokenLookupDb(users=[user])

        result = users.verify_email_link(token=token, db=db)

        self.assertIs(result, user)
        self.assertTrue(user.is_email_verified)
        self.assertIsNone(user.email_verification_token_hash)
        self.assertIsNone(user.email_verification_token_expires_at)

    def test_email_change_link_still_changes_email(self):
        user = artifact_user(201)
        token = "fresh-change-token"
        user.pending_email = "changed@example.com"
        user.email_change_token_hash = auth.get_password_hash(token)
        user.email_change_token_expires_at = _now() + timedelta(hours=1)
        db = TokenLookupDb(users=[user])

        result = users.confirm_email_change(request=FakeRequest(), token=token, db=db)

        self.assertEqual(user.email, "changed@example.com")
        self.assertIsNone(user.pending_email)
        self.assertIsNone(user.email_change_token_hash)
        self.assertIn("access_token", result)
        self.assertTrue(any(isinstance(o, models.UserSession) for o in db.added))

    def test_phone_verification_still_works(self):
        user = artifact_user(202)
        user.is_phone_verified = False
        code = "246810"
        user.phone_verification_code_hash = auth.get_password_hash(code)
        user.phone_verification_expires_at = _now() + timedelta(minutes=10)
        db = FirstLookupDb(user)
        payload = schemas.UserVerifyPhone(email=user.email, code=code)

        result = users.verify_phone(request=FakeRequest(), payload=payload, db=db)

        self.assertIs(result, user)
        self.assertTrue(user.is_phone_verified)
        self.assertIsNone(user.phone_verification_code_hash)

    def test_password_reset_still_works(self):
        user = artifact_user(203)
        code = "135790"
        user.password_reset_token_hash = auth.get_password_hash(code)
        user.password_reset_expires_at = _now() + timedelta(minutes=15)
        db = FirstLookupDb(user)
        payload = schemas.ResetPasswordRequest(
            email=user.email, code=code, new_password="BrandNewPass9!"
        )

        result = users.reset_password(request=FakeRequest(), payload=payload, db=db)

        self.assertEqual(result, {"message": "ok"})
        self.assertTrue(auth.verify_password("BrandNewPass9!", user.hashed_password))
        self.assertIsNone(user.password_reset_token_hash)


if __name__ == "__main__":
    unittest.main()
