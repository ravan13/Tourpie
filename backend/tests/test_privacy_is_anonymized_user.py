"""Unit tests for the canonical ``app.privacy.is_anonymized_user`` helper.

Phase 1 of the Privacy & Data Protection workstream consolidated the
anonymized-user detection that previously lived (duplicated) inside
``app.routers.trip_marketplace``. These tests pin the marker semantics so a
later phase cannot silently change what counts as an anonymized account.

Run with:
    backend/.venv/Scripts/python.exe tests/test_privacy_is_anonymized_user.py
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models, privacy  # noqa: E402
from app.routers import trip_marketplace  # noqa: E402


def _user(**attrs):
    """A duck-typed stand-in for a ``models.User`` row (only markers matter)."""
    return types.SimpleNamespace(**attrs)


class IsAnonymizedUserMarkerTests(unittest.TestCase):
    def test_synthetic_email_marker_is_anonymized(self):
        self.assertTrue(
            privacy.is_anonymized_user(_user(email="deleted+7@example.invalid"))
        )

    def test_synthetic_email_marker_with_collision_suffix_is_anonymized(self):
        self.assertTrue(
            privacy.is_anonymized_user(_user(email="deleted+7-3@example.invalid"))
        )

    def test_synthetic_email_marker_is_case_and_whitespace_insensitive(self):
        self.assertTrue(
            privacy.is_anonymized_user(_user(email="  Deleted+42@Example.Invalid "))
        )

    def test_deleted_account_marker_is_anonymized(self):
        # ``banned_reason`` alone catches a scrubbed row even if the email differs.
        self.assertTrue(
            privacy.is_anonymized_user(
                _user(email="someone@example.com", banned_reason="deleted")
            )
        )

    def test_ordinary_banned_user_is_not_anonymized(self):
        self.assertFalse(
            privacy.is_anonymized_user(
                _user(email="spammer@example.com", is_banned=True, banned_reason="spam")
            )
        )

    def test_other_ban_reason_is_not_anonymized(self):
        self.assertFalse(
            privacy.is_anonymized_user(
                _user(email="abuser@example.com", is_banned=True, banned_reason="abuse")
            )
        )

    def test_anonymized_user_recognized_after_banned_reason_cleared(self):
        # ``unban_user`` clears ``banned_reason``; the synthetic email signature
        # remains, so the account must still be classified as anonymized.
        self.assertTrue(
            privacy.is_anonymized_user(
                _user(email="deleted+9@example.invalid", banned_reason=None)
            )
        )

    def test_normal_active_user_is_not_anonymized(self):
        self.assertFalse(
            privacy.is_anonymized_user(_user(email="ann@example.com", banned_reason=None))
        )

    def test_none_user_is_not_anonymized(self):
        self.assertFalse(privacy.is_anonymized_user(None))

    def test_object_without_markers_is_not_anonymized(self):
        self.assertFalse(privacy.is_anonymized_user(_user()))

    def test_lookalike_emails_are_not_anonymized(self):
        for email in (
            "deleted+abc@example.invalid",      # non-numeric id
            "deleted+7@example.com",            # wrong domain
            "notdeleted+7@example.invalid",     # prefix only
            "deleted+7@example.invalid.evil",   # trailing data
            "",                                 # empty
            None,                               # missing
        ):
            with self.subTest(email=email):
                self.assertFalse(privacy.is_anonymized_user(_user(email=email)))

    def test_orm_user_instance_is_supported(self):
        self.assertTrue(
            privacy.is_anonymized_user(models.User(email="deleted+1@example.invalid"))
        )


class TripMarketplaceUsesCanonicalHelperTests(unittest.TestCase):
    def test_router_uses_the_canonical_helper(self):
        self.assertIs(trip_marketplace.is_anonymized_user, privacy.is_anonymized_user)

    def test_actor_name_hides_anonymized_user(self):
        self.assertIsNone(
            trip_marketplace._actor_name(_user(email="deleted+5@example.invalid"))
        )

    def test_actor_name_hides_user_with_only_deleted_marker(self):
        self.assertIsNone(
            trip_marketplace._actor_name(
                _user(email="x@example.com", banned_reason="deleted")
            )
        )

    def test_actor_name_returns_name_for_normal_user(self):
        self.assertEqual(
            trip_marketplace._actor_name(_user(display_name="Ann", email="a@example.com")),
            "Ann",
        )

    def test_actor_name_falls_back_to_email_for_normal_user(self):
        self.assertEqual(
            trip_marketplace._actor_name(
                _user(full_name=None, display_name=None, email="a@example.com")
            ),
            "a@example.com",
        )

    def test_actor_name_none_for_missing_user(self):
        self.assertIsNone(trip_marketplace._actor_name(None))


if __name__ == "__main__":
    unittest.main()
