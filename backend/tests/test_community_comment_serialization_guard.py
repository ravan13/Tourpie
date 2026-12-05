"""Focused regression test for the CommunityComment related-user serialization guard.

``update_comment`` previously resolved the related ``User`` and passed it straight
into ``schemas.UserPublic.model_validate(...)`` without a ``None`` check. When a
comment's ``user_id`` referenced a user row that no longer exists, the lookup
returned ``None`` and Pydantic raised a ``ValidationError`` (HTTP 500).

These tests pin the defensive contract used by the sibling call sites: an existing
user is serialized with ``UserPublic``; a missing user yields ``None`` and the
endpoint still returns normally.

No database is used: ``db`` is a scripted fake and the router is imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_community_comment_serialization_guard.py
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models  # noqa: E402
from app.routers import community  # noqa: E402


class FakeResult:
    """Chainable query stub; ``first()``/``all()`` unwrap the scripted result."""

    def __init__(self, result):
        self._result = result

    def filter(self, *args, **kwargs):
        return self

    def options(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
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
        self.refreshed = []

    def query(self, *args, **kwargs):
        self.query_calls += 1
        return FakeResult(self._results.pop(0) if self._results else [])

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        self.refreshed.append(obj)


def make_comment(comment_id=1, user_id=100):
    return types.SimpleNamespace(
        id=comment_id,
        user_id=user_id,
        body="original",
        is_hidden=False,
        status="visible",
        updated_at=None,
        user="stale-sentinel",
    )


def make_user(uid=100, full_name="Ann Lee"):
    return types.SimpleNamespace(id=uid, full_name=full_name, avatar_url=None)


def admin():
    return types.SimpleNamespace(id=1, role=models.UserRole.ADMIN, agency_id=None)


def request_body(text="Hello world"):
    return types.SimpleNamespace(body=text)


class UpdateCommentSerializationGuardTests(unittest.TestCase):
    def test_missing_user_serializes_related_user_as_none(self):
        # Comment row exists; the referenced user row does NOT (lookup -> None).
        comment = make_comment(comment_id=7, user_id=100)
        db = FakeDb([[comment], []])  # 1) comment lookup, 2) user lookup -> missing

        result = community.update_comment(
            comment_id=7, body=request_body(), user=admin(), db=db
        )

        # No Pydantic ValidationError / HTTP 500 raised, and the related user is None.
        self.assertIsNone(result.user)
        self.assertIs(result, comment)
        self.assertEqual(db.query_calls, 2)
        # Benign text: no moderation row added, and the update still committed.
        self.assertEqual(db.added, [])
        self.assertEqual(db.commits, 1)

    def test_existing_user_is_serialized_with_user_public(self):
        comment = make_comment(comment_id=8, user_id=100)
        db = FakeDb([[comment], [make_user(100, "Ann Lee")]])

        result = community.update_comment(
            comment_id=8, body=request_body("Nice trip"), user=admin(), db=db
        )

        self.assertIsNotNone(result.user)
        self.assertEqual(result.user.id, 100)
        self.assertEqual(result.user.full_name, "Ann Lee")
        self.assertEqual(db.query_calls, 2)

    def test_missing_user_is_none_not_a_stale_value(self):
        # The pre-existing attribute must be overwritten with None, not left stale.
        comment = make_comment(comment_id=9, user_id=404)
        db = FakeDb([[comment], []])

        result = community.update_comment(
            comment_id=9, body=request_body(), user=admin(), db=db
        )

        self.assertIsNone(result.user)
        self.assertEqual(result.body, "Hello world")


if __name__ == "__main__":
    unittest.main(verbosity=2)
