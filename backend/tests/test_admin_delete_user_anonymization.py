"""Focused tests for the ``admin_delete_user`` profile-data cleanup (Privacy 2B-1).

``admin_delete_user`` soft-deletes an account: it keeps the row (so every foreign
key stays valid) but scrubs the profile and stamps the anonymization markers.
Phase 2B-1 adds ``avatar_url`` to the set of cleared profile fields so a retained
avatar cannot leak through public responses.

These tests pin the scrubbing contract and confirm that an ordinary moderation
ban (which also sets ``is_banned``) does *not* trigger anonymization.

No database is used: ``db`` is a scripted fake and the routers are imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_admin_delete_user_anonymization.py
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models, privacy  # noqa: E402
from app.routers import users, moderation  # noqa: E402


class FakeResult:
    """Chainable query stub; ``first()``/``all()`` unwrap the scripted result."""

    def __init__(self, result):
        self._result = result

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._result[0] if self._result else None

    def all(self):
        return self._result


class FakeDb:
    """Scripted session returning queued results in query order."""

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0
        self.added = []
        self.commits = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        return FakeResult(self._results.pop(0) if self._results else [])

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        pass


def make_target_user(uid=100):
    """A regular account with every profile field populated before deletion."""
    return types.SimpleNamespace(
        id=uid,
        role=models.UserRole.USER,
        email="ann@example.com",
        full_name="Ann Lee",
        avatar_url="https://cdn.example.com/real-avatar.png",
        phone_number="+15551234567",
        country="AZ",
        preferred_destinations=["Baku"],
        budget_range="1000-2000",
        travel_style="relaxed",
        interests=["food"],
        onboarding_completed=True,
        is_verified=True,
        is_email_verified=True,
        is_phone_verified=True,
        hashed_password="original-hash",
        is_banned=False,
        banned_until=None,
        banned_reason=None,
    )


def admin():
    return types.SimpleNamespace(id=1, role=models.UserRole.ADMIN)


class AdminDeleteAnonymizationTests(unittest.TestCase):
    def _delete(self, uid=100):
        target = make_target_user(uid)
        # 1) target lookup -> the user; 2) email-collision check -> none found.
        db = FakeDb([[target], []])
        result = users.admin_delete_user(user_id=uid, current_user=admin(), db=db)
        return target, db, result

    def test_avatar_url_is_cleared(self):
        target, _, _ = self._delete()
        self.assertIsNone(target.avatar_url)

    def test_profile_fields_are_anonymized(self):
        target, _, _ = self._delete()
        self.assertIsNone(target.full_name)
        self.assertIsNone(target.phone_number)
        self.assertIsNone(target.country)
        self.assertIsNone(target.preferred_destinations)
        self.assertIsNone(target.budget_range)
        self.assertIsNone(target.travel_style)
        self.assertIsNone(target.interests)
        self.assertFalse(target.onboarding_completed)
        self.assertFalse(target.is_verified)
        self.assertFalse(target.is_email_verified)
        self.assertFalse(target.is_phone_verified)

    def test_synthetic_email_and_password_are_rewritten(self):
        target, _, _ = self._delete()
        self.assertEqual(target.email, "deleted+100@example.invalid")
        self.assertNotEqual(target.hashed_password, "original-hash")

    def test_permanent_ban_marker_set(self):
        target, _, _ = self._delete()
        self.assertTrue(target.is_banned)
        self.assertIsNone(target.banned_until)
        self.assertEqual(target.banned_reason, "deleted")

    def test_resulting_account_is_recognized_as_anonymized(self):
        target, _, _ = self._delete()
        self.assertTrue(privacy.is_anonymized_user(target))

    def test_deletion_still_commits_and_reports(self):
        _, db, result = self._delete()
        self.assertEqual(result, {"message": "deleted"})
        self.assertEqual(db.commits, 1)

    def test_deleting_an_admin_is_rejected(self):
        target = make_target_user(5)
        target.role = models.UserRole.ADMIN
        db = FakeDb([[target]])
        with self.assertRaises(Exception) as ctx:
            users.admin_delete_user(user_id=5, current_user=admin(), db=db)
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)
        # No scrubbing happened.
        self.assertEqual(target.avatar_url, "https://cdn.example.com/real-avatar.png")


class OrdinaryBanDoesNotAnonymizeTests(unittest.TestCase):
    def test_moderation_ban_leaves_profile_and_avatar_intact(self):
        target = make_target_user(200)
        body = types.SimpleNamespace(duration_days=7, reason="spam")
        db = FakeDb([[target]])  # target lookup only

        result = moderation.ban_user(user_id=200, body=body, user=admin(), db=db)

        self.assertEqual(result, {"message": "banned"})
        self.assertTrue(target.is_banned)
        self.assertEqual(target.banned_reason, "spam")
        # An ordinary ban is not an anonymization: profile identity is untouched.
        self.assertEqual(target.email, "ann@example.com")
        self.assertEqual(target.full_name, "Ann Lee")
        self.assertEqual(target.avatar_url, "https://cdn.example.com/real-avatar.png")
        self.assertFalse(privacy.is_anonymized_user(target))


if __name__ == "__main__":
    unittest.main()
