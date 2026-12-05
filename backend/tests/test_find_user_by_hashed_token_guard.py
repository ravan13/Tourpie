"""Focused tests for the token-hash lookup anonymization guard (Privacy 2B-6b).

``_find_user_by_hashed_token`` resolves an account from a raw link token by
scanning rows with a matching, non-expired stored hash. Phase 2B-6b hardens it so
an anonymized (deleted) account is never returned, even if a matching, unexpired
token hash somehow survives on the row — defence in depth behind the Phase 2B-6a
artifact cleanup.

These tests pin:
  * an anonymized user with a matching, non-expired hash is not returned
    (both marker forms: synthetic email and ``banned_reason == "deleted"``),
  * a normal user with a matching, non-expired hash is still returned,
  * expired, unmatched and empty-hash behavior is unchanged,
  * a matching anonymized row does not shadow a later normal match.

No database is used: ``db`` is a scripted fake and the router module is imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_find_user_by_hashed_token_guard.py
"""

import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import auth  # noqa: E402
from app.routers import users  # noqa: E402


HASH_ATTR = "email_change_token_hash"
EXPIRES_ATTR = "email_change_token_expires_at"


def _now():
    return datetime.now(timezone.utc)


class FakeQuery:
    def __init__(self, rows=None):
        if rows is None:
            self._rows = []
        elif isinstance(rows, list):
            self._rows = rows
        else:
            self._rows = [rows]

    def filter(self, *args, **kwargs):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class FakeDb:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def query(self, entity, *args, **kwargs):
        return FakeQuery(self._rows)


def make_user(uid, *, email, token=None, expires_at=None, is_banned=False, banned_reason=None):
    """A user-shaped row carrying the token-hash columns the resolver reads."""
    return types.SimpleNamespace(
        id=uid,
        email=email,
        is_banned=is_banned,
        banned_reason=banned_reason,
        **{
            HASH_ATTR: (auth.get_password_hash(token) if token is not None else None),
            EXPIRES_ATTR: expires_at,
        },
    )


def find(rows, token):
    db = FakeDb(rows)
    return users._find_user_by_hashed_token(
        db, hash_attr=HASH_ATTR, expires_attr=EXPIRES_ATTR, token=token
    )


class AnonymizedUserIsNeverReturnedTests(unittest.TestCase):
    def test_synthetic_email_and_reason_markers_are_skipped(self):
        token = "live-token"
        anon = make_user(
            1,
            email="deleted+1@example.invalid",
            token=token,
            expires_at=_now() + timedelta(hours=1),
            is_banned=True,
            banned_reason="deleted",
        )
        self.assertIsNone(find([anon], token))

    def test_synthetic_email_marker_alone_is_skipped(self):
        # banned_reason may have been cleared by a later unban; the email marker
        # alone must still classify the row as anonymized.
        token = "live-token"
        anon = make_user(
            2,
            email="deleted+2-1@example.invalid",
            token=token,
            expires_at=_now() + timedelta(hours=1),
            banned_reason=None,
        )
        self.assertIsNone(find([anon], token))

    def test_deleted_reason_marker_alone_is_skipped(self):
        token = "live-token"
        anon = make_user(
            3,
            email="someone@example.com",
            token=token,
            expires_at=_now() + timedelta(hours=1),
            is_banned=True,
            banned_reason="deleted",
        )
        self.assertIsNone(find([anon], token))

    def test_anonymized_row_does_not_shadow_a_later_normal_match(self):
        token = "shared-token"
        anon = make_user(
            4,
            email="deleted+4@example.invalid",
            token=token,
            expires_at=_now() + timedelta(hours=1),
            is_banned=True,
            banned_reason="deleted",
        )
        normal = make_user(
            5,
            email="ann@example.com",
            token=token,
            expires_at=_now() + timedelta(hours=1),
        )
        self.assertIs(find([anon, normal], token), normal)


class NormalLookupBehaviourUnchangedTests(unittest.TestCase):
    def test_normal_user_with_valid_token_is_returned(self):
        token = "live-token"
        user = make_user(
            10,
            email="ann@example.com",
            token=token,
            expires_at=_now() + timedelta(hours=1),
        )
        self.assertIs(find([user], token), user)

    def test_expired_token_is_not_returned(self):
        token = "live-token"
        user = make_user(
            11,
            email="ann@example.com",
            token=token,
            expires_at=_now() - timedelta(minutes=1),
        )
        self.assertIsNone(find([user], token))

    def test_unmatched_token_is_not_returned(self):
        user = make_user(
            12,
            email="ann@example.com",
            token="issued-token",
            expires_at=_now() + timedelta(hours=1),
        )
        self.assertIsNone(find([user], "a-different-token"))

    def test_empty_hash_is_not_returned(self):
        user = make_user(
            13,
            email="ann@example.com",
            token=None,
            expires_at=_now() + timedelta(hours=1),
        )
        self.assertIsNone(find([user], "any-token"))

    def test_missing_expiry_is_not_returned(self):
        user = make_user(14, email="ann@example.com", token="issued-token", expires_at=None)
        self.assertIsNone(find([user], "issued-token"))


if __name__ == "__main__":
    unittest.main()
