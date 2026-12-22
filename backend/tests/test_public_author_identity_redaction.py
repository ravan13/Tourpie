"""Phase 2B-2: public review / community author identity redaction.

Anonymized (deleted) accounts keep their ``avatar_url`` (``admin_delete_user``
does not clear it), which used to be exposed through ``schemas.UserPublic`` in
public package-review and community responses. The read-path guards
``packages._public_review_author`` and ``community._public_author`` now render an
anonymized author with ``full_name`` and ``avatar_url`` set to ``None`` while
preserving the pseudonymous ``id``. Normal authors are unchanged, and missing
authors remain ``None``.

These tests exercise the endpoints with a scripted fake ``db`` and confirm the
stored ORM objects are not mutated (redaction happens on the response only).

Run with:
    backend/.venv/Scripts/python.exe tests/test_public_author_identity_redaction.py
"""

import datetime
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models, schemas  # noqa: E402
from app.routers import community, packages  # noqa: E402

NOW = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)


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

    def offset(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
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

    def query(self, *args, **kwargs):
        self.query_calls += 1
        return FakeResult(self._results.pop(0) if self._results else [])


def make_anonymized_user(uid):
    """A row scrubbed by ``admin_delete_user``: profile cleared, avatar retained."""
    return types.SimpleNamespace(
        id=uid,
        full_name=None,
        avatar_url="https://cdn.example.com/real-avatar.png",
        email=f"deleted+{uid}@example.invalid",
        banned_reason="deleted",
    )


def make_normal_user(uid, name="Ann Lee", avatar="https://cdn.example.com/ann.png"):
    return types.SimpleNamespace(
        id=uid,
        full_name=name,
        avatar_url=avatar,
        email="ann@example.com",
        banned_reason=None,
    )


def make_review(review_id, user):
    return types.SimpleNamespace(
        id=review_id,
        package_id=1,
        user_id=(user.id if user is not None else None),
        rating=5,
        comment="Great trip",
        is_hidden=False,
        created_at=NOW,
        user=user,
    )


def make_post(post_id, user):
    return types.SimpleNamespace(
        id=post_id,
        user_id=(user.id if user is not None else None),
        title="Title",
        body="Body",
        images=None,
        likes_count=0,
        comments_count=0,
        shares_count=0,
        is_hidden=False,
        status="approved",
        created_at=NOW,
        updated_at=NOW,
        user=user,
    )


def make_comment(comment_id, user):
    return types.SimpleNamespace(
        id=comment_id,
        post_id=1,
        user_id=(user.id if user is not None else None),
        body="Nice",
        is_hidden=False,
        status="approved",
        created_at=NOW,
        updated_at=NOW,
        user=user,
    )


class ReviewAuthorRedactionTests(unittest.TestCase):
    def test_anonymized_review_author_is_redacted(self):
        anon = make_anonymized_user(100)
        db = FakeDb([[types.SimpleNamespace(id=1)], [make_review(1, anon)]])

        result = packages.get_package_reviews(package_id=1, db=db)

        self.assertEqual(len(result), 1)
        self.assertIsNone(result[0].user.avatar_url)
        self.assertIsNone(result[0].user.full_name)
        # Pseudonymous id is preserved.
        self.assertEqual(result[0].user.id, 100)
        # The stored user object itself is untouched (read-path redaction only).
        self.assertEqual(anon.avatar_url, "https://cdn.example.com/real-avatar.png")

    def test_normal_review_author_is_preserved(self):
        author = make_normal_user(200, "Ann Lee", "https://cdn.example.com/ann.png")
        db = FakeDb([[types.SimpleNamespace(id=1)], [make_review(2, author)]])

        result = packages.get_package_reviews(package_id=1, db=db)

        self.assertEqual(result[0].user.avatar_url, "https://cdn.example.com/ann.png")
        self.assertEqual(result[0].user.full_name, "Ann Lee")
        self.assertEqual(result[0].user.id, 200)

    def test_missing_review_author_is_safe(self):
        db = FakeDb([[types.SimpleNamespace(id=1)], [make_review(3, None)]])

        result = packages.get_package_reviews(package_id=1, db=db)

        self.assertIsNone(result[0].user)


class ReviewOrmRelationshipRegressionTests(unittest.TestCase):
    """Regression: ``get_package_reviews`` must not assign a Pydantic model to
    the ORM ``Review.user`` relationship.

    Real mapped instances are used here (unlike the ``SimpleNamespace`` stubs
    above) because the defect only surfaces with SQLAlchemy instrumentation:
    assigning a ``UserPublic`` to ``Review.user``, which declares
    ``back_populates="reviews"``, raises
    ``AttributeError: 'UserPublic' object has no attribute '_sa_instance_state'``.
    """

    def test_real_orm_relationship_is_not_overwritten(self):
        author = models.User(
            id=200,
            email="ann@example.com",
            full_name="Ann Lee",
            avatar_url="https://cdn.example.com/ann.png",
        )
        review = models.Review(
            id=7,
            user_id=200,
            package_id=1,
            rating=5,
            comment="Great trip",
            is_hidden=False,
            created_at=NOW,
        )
        review.user = author
        db = FakeDb([[types.SimpleNamespace(id=1)], [review]])

        result = packages.get_package_reviews(package_id=1, db=db)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].id, 7)
        self.assertIsInstance(result[0].user, schemas.UserPublic)
        self.assertEqual(result[0].user.full_name, "Ann Lee")
        # The mapped relationship still references the real ORM author.
        self.assertIs(review.user, author)


class CommunityAuthorRedactionTests(unittest.TestCase):
    def test_anonymized_post_author_is_redacted(self):
        anon = make_anonymized_user(100)
        db = FakeDb([[make_post(1, anon)]])

        posts = community.list_posts(user=None, db=db)

        self.assertIsNone(posts[0].user.avatar_url)
        self.assertIsNone(posts[0].user.full_name)
        self.assertEqual(posts[0].user.id, 100)
        self.assertEqual(anon.avatar_url, "https://cdn.example.com/real-avatar.png")

    def test_normal_post_author_is_preserved(self):
        author = make_normal_user(200)
        db = FakeDb([[make_post(1, author)]])

        posts = community.list_posts(user=None, db=db)

        self.assertEqual(posts[0].user.full_name, "Ann Lee")
        self.assertEqual(posts[0].user.avatar_url, "https://cdn.example.com/ann.png")

    def test_anonymized_comment_author_is_redacted(self):
        anon = make_anonymized_user(100)
        db = FakeDb([[make_comment(1, anon)]])

        rows = community.list_comments(post_id=1, user=None, db=db)

        self.assertIsNone(rows[0].user.avatar_url)
        self.assertIsNone(rows[0].user.full_name)
        self.assertEqual(rows[0].user.id, 100)

    def test_normal_comment_author_is_preserved(self):
        author = make_normal_user(200)
        db = FakeDb([[make_comment(1, author)]])

        rows = community.list_comments(post_id=1, user=None, db=db)

        self.assertEqual(rows[0].user.full_name, "Ann Lee")
        self.assertEqual(rows[0].user.avatar_url, "https://cdn.example.com/ann.png")

    def test_missing_comment_author_is_safe(self):
        db = FakeDb([[make_comment(1, None)]])

        rows = community.list_comments(post_id=1, user=None, db=db)

        self.assertIsNone(rows[0].user)


class PublicAuthorHelperTests(unittest.TestCase):
    def test_community_helper_anonymized(self):
        author = community._public_author(make_anonymized_user(100))
        self.assertIsNone(author.avatar_url)
        self.assertIsNone(author.full_name)
        self.assertEqual(author.id, 100)

    def test_community_helper_normal_and_missing(self):
        normal = community._public_author(make_normal_user(200))
        self.assertEqual(normal.full_name, "Ann Lee")
        self.assertEqual(normal.avatar_url, "https://cdn.example.com/ann.png")
        self.assertIsNone(community._public_author(None))

    def test_review_helper_anonymized(self):
        author = packages._public_review_author(make_anonymized_user(100))
        self.assertIsNone(author.avatar_url)
        self.assertIsNone(author.full_name)
        self.assertEqual(author.id, 100)

    def test_review_helper_normal_and_missing(self):
        normal = packages._public_review_author(make_normal_user(200))
        self.assertEqual(normal.full_name, "Ann Lee")
        self.assertEqual(normal.avatar_url, "https://cdn.example.com/ann.png")
        self.assertIsNone(packages._public_review_author(None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
