"""Tests for the Review ``(user_id, package_id)`` uniqueness protection.

Covers four things without touching any external database:

  * the ORM model declares the named unique index ``uq_reviews_user_package``;
  * the index is enforced by the database, so a duplicate insert is rejected
    with an ``IntegrityError`` and an existing review can still be updated;
  * ``create_review`` converts a lost insert race into an update of the winning
    row instead of leaking the raw database error to the client;
  * the ordinary create / update upsert paths are unchanged.

The database-level tests use a disposable in-memory SQLite database built from
``app.database.Base.metadata``. No PostgreSQL, production or external database
is contacted.

Run with:
    backend/.venv/Scripts/python.exe tests/test_review_unique_constraint.py
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import packages  # noqa: E402

INDEX_NAME = "uq_reviews_user_package"


# --------------------------------------------------------------------------- #
# Model metadata
# --------------------------------------------------------------------------- #
class ModelMetadataTests(unittest.TestCase):
    def test_review_declares_the_named_unique_index(self):
        indexes = {ix.name: ix for ix in models.Review.__table__.indexes}
        self.assertIn(INDEX_NAME, indexes)
        index = indexes[INDEX_NAME]
        self.assertTrue(index.unique)
        self.assertEqual(tuple(index.columns.keys()), ("user_id", "package_id"))

    def test_it_is_the_only_composite_unique_index_on_reviews(self):
        composite_unique = {
            ix.name
            for ix in models.Review.__table__.indexes
            if ix.unique and len(ix.columns) > 1
        }
        self.assertEqual(composite_unique, {INDEX_NAME})


# --------------------------------------------------------------------------- #
# Database-level enforcement (disposable in-memory SQLite)
# --------------------------------------------------------------------------- #
class DatabaseEnforcementTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_duplicate_pair_insert_is_rejected(self):
        self.db.add(models.Review(user_id=1, package_id=2, rating=5, comment="first"))
        self.db.commit()

        self.db.add(models.Review(user_id=1, package_id=2, rating=3, comment="second"))
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()

        self.assertEqual(self.db.query(models.Review).count(), 1)

    def test_distinct_pairs_are_allowed(self):
        self.db.add_all(
            [
                models.Review(user_id=1, package_id=2, rating=5, comment="a"),
                models.Review(user_id=1, package_id=3, rating=4, comment="b"),
                models.Review(user_id=2, package_id=2, rating=3, comment="c"),
            ]
        )
        self.db.commit()
        self.assertEqual(self.db.query(models.Review).count(), 3)

    def test_null_keys_do_not_conflict(self):
        # A unique index treats NULLs as distinct, so these two rows coexist.
        self.db.add_all(
            [
                models.Review(user_id=1, package_id=None, rating=5, comment="a"),
                models.Review(user_id=1, package_id=None, rating=4, comment="b"),
            ]
        )
        self.db.commit()
        self.assertEqual(self.db.query(models.Review).count(), 2)

    def test_updating_an_existing_review_still_works(self):
        review = models.Review(user_id=1, package_id=2, rating=5, comment="a")
        self.db.add(review)
        self.db.commit()

        review.rating = 1
        review.comment = "changed"
        self.db.commit()

        rows = self.db.query(models.Review).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].rating, 1)
        self.assertEqual(rows[0].comment, "changed")


# --------------------------------------------------------------------------- #
# create_review conflict handling (scripted fake session)
# --------------------------------------------------------------------------- #
class FakeResult:
    """Query stub whose ``filter`` chain is inert and whose terminal returns the
    single scripted value for this query."""

    def __init__(self, result):
        self._result = result

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._result

    def all(self):
        return self._result if isinstance(self._result, list) else []


class FakeDb:
    """Scripted session consuming one queued result per ``query()`` call."""

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0
        self.added = []
        self.commit_calls = 0
        self.refresh_calls = 0
        self.rollback_calls = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        return FakeResult(self._results.pop(0) if self._results else None)

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commit_calls += 1

    def refresh(self, obj):
        self.refresh_calls += 1

    def rollback(self):
        self.rollback_calls += 1


class ConflictFakeDb(FakeDb):
    """FakeDb whose next ``commit()`` raises a unique-violation ``IntegrityError``.

    Simulates the losing side of an insert race against the unique index.
    """

    def __init__(self, results=(), fail_next=1):
        super().__init__(results)
        self._fail_next = fail_next

    def commit(self):
        if self._fail_next > 0:
            self._fail_next -= 1
            raise IntegrityError(
                'INSERT INTO reviews (user_id, package_id) VALUES (1, 10)',
                {},
                Exception('duplicate key value violates unique constraint "%s"' % INDEX_NAME),
            )
        super().commit()


def make_package(package_id=10):
    return types.SimpleNamespace(id=package_id)


def make_booking(status="completed", user_id=1, package_id=10):
    return types.SimpleNamespace(id=1, user_id=user_id, package_id=package_id, status=status)


def user(uid=1):
    return types.SimpleNamespace(id=uid)


def body(package_id=10, rating=5, comment="Great trip"):
    return schemas.ReviewCreate(package_id=package_id, rating=rating, comment=comment)


class CreateReviewConflictTests(unittest.TestCase):
    def test_lost_race_falls_back_to_updating_the_winning_review(self):
        winner = models.Review(user_id=1, package_id=10, rating=2, comment="old")
        db = ConflictFakeDb([make_package(10), make_booking("completed"), None, winner])

        result = packages.create_review(
            package_id=10, body=body(rating=4, comment="Updated"), user=user(1), db=db
        )

        self.assertIs(result, winner)
        self.assertEqual(result.rating, 4)
        self.assertEqual(result.comment, "Updated")
        self.assertFalse(result.is_hidden)
        self.assertEqual(db.rollback_calls, 1)
        # The failed insert commit raised; the fallback update commits once.
        self.assertEqual(db.commit_calls, 1)

    def test_lost_race_without_a_winner_returns_conflict(self):
        db = ConflictFakeDb([make_package(10), make_booking("completed"), None, None])

        with self.assertRaises(HTTPException) as ctx:
            packages.create_review(package_id=10, body=body(), user=user(1), db=db)

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "Review already exists")
        # The raw database error text is never surfaced to the client.
        self.assertNotIn(INDEX_NAME, str(ctx.exception.detail))
        self.assertEqual(db.rollback_calls, 1)


class CreateReviewUpsertRegressionTests(unittest.TestCase):
    def test_successful_create_does_not_roll_back(self):
        db = FakeDb([make_package(10), make_booking("completed"), None])

        result = packages.create_review(
            package_id=10, body=body(rating=5, comment="Loved it"), user=user(1), db=db
        )

        self.assertEqual(result.package_id, 10)
        self.assertEqual(result.user_id, 1)
        self.assertEqual(result.rating, 5)
        self.assertEqual(db.rollback_calls, 0)
        self.assertEqual(db.commit_calls, 1)
        self.assertEqual(db.refresh_calls, 1)

    def test_existing_review_update_does_not_roll_back(self):
        existing = models.Review(user_id=1, package_id=10, rating=2, comment="old")
        db = FakeDb([make_package(10), make_booking("completed"), existing])

        result = packages.create_review(
            package_id=10, body=body(rating=4, comment="Updated"), user=user(1), db=db
        )

        self.assertIs(result, existing)
        self.assertEqual(result.rating, 4)
        self.assertEqual(result.comment, "Updated")
        self.assertEqual(db.added, [])
        self.assertEqual(db.rollback_calls, 0)
        self.assertEqual(db.commit_calls, 1)


if __name__ == "__main__":
    unittest.main()
