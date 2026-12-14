"""Isolated SQLite foreign-key enforcement harness.

This harness is deliberately self-contained: it declares its own throwaway
tables (prefixed ``harness_``) with their own ``declarative_base()`` and never
imports ``app.models`` or any application module. It therefore cannot change
production models, existing migrations or existing tests, and it does not
implement Alembic revision 0008.

SQLite disables foreign-key enforcement by default, so every engine built here
turns it on for the connection (``PRAGMA foreign_keys=ON``. A per-engine
``connect`` listener is used -- never a global ``Engine`` listener -- so no other
test or the production ``app.database`` engine is affected.

The tables mirror the *decided* rows of ``docs/REFERENTIAL_INTEGRITY_POLICY.md``
(§10) without taking any side on the unresolved decisions #2, #5, #6 or #7:

* ``harness_booking``      -> ``ON DELETE RESTRICT`` (history-critical)
* ``harness_conversation`` -> ``ON DELETE SET NULL`` (retained, actor cleared)
* ``harness_favorite``     -> ``ON DELETE CASCADE``  (disposable scaffolding)
* ``harness_account_history`` -> ``ON DELETE RESTRICT`` (business history)

Run with:
    backend/.venv/Scripts/python.exe tests/test_foreign_key_enforcement_harness.py
"""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import (  # noqa: E402
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    create_engine,
    event,
    text,
)
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import declarative_base, sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402


NOW = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)


# --- isolated schema --------------------------------------------------------

HarnessBase = declarative_base()


class HarnessAccount(HarnessBase):
    """Stand-in for a user/agency row that may be soft-deleted and anonymized."""

    __tablename__ = "harness_account"

    id = Column(Integer, primary_key=True)
    email = Column(String, nullable=False)
    full_name = Column(String, nullable=False)
    status = Column(String, nullable=False, default="active")
    deleted_at = Column(DateTime, nullable=True)


class HarnessAccountHistory(HarnessBase):
    """History-critical child: financial/business history that must be kept."""

    __tablename__ = "harness_account_history"

    id = Column(Integer, primary_key=True)
    user_id = Column(
        Integer,
        ForeignKey("harness_account.id", ondelete="RESTRICT"),
        nullable=False,
    )
    amount = Column(Integer, nullable=False)


class HarnessPackage(HarnessBase):
    """Stand-in for a package row that owns several children."""

    __tablename__ = "harness_package"

    id = Column(Integer, primary_key=True)
    title = Column(String, nullable=False)
    status = Column(String, nullable=False, default="active")
    archived_at = Column(DateTime, nullable=True)


class HarnessBooking(HarnessBase):
    """History-critical child: RESTRICT must block the parent delete."""

    __tablename__ = "harness_booking"

    id = Column(Integer, primary_key=True)
    package_id = Column(
        Integer,
        ForeignKey("harness_package.id", ondelete="RESTRICT"),
        nullable=False,
    )


class HarnessConversation(HarnessBase):
    """Retained child: the parent goes away, the actor FK is cleared."""

    __tablename__ = "harness_conversation"

    id = Column(Integer, primary_key=True)
    package_id = Column(
        Integer,
        ForeignKey("harness_package.id", ondelete="SET NULL"),
        nullable=True,
    )


class HarnessFavorite(HarnessBase):
    """Disposable scaffolding: explicitly approved for CASCADE."""

    __tablename__ = "harness_favorite"

    id = Column(Integer, primary_key=True)
    package_id = Column(
        Integer,
        ForeignKey("harness_package.id", ondelete="CASCADE"),
        nullable=False,
    )


def _create_fk_engine():
    """Build an in-memory SQLite engine with foreign keys enforced.

    The ``connect`` listener is registered on *this* engine instance only, so
    foreign-key enforcement bleeding into other engines is impossible.
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


class ForeignKeyHarnessBase(unittest.TestCase):
    def setUp(self):
        self.engine = _create_fk_engine()
        HarnessBase.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
        self.db = self.Session()
        self.addCleanup(self.db.close)

    # -- fixtures ---------------------------------------------------------
    def seed_package(self, title="Baku City Break"):
        package = HarnessPackage(title=title)
        self.db.add(package)
        self.db.commit()
        return package

    def seed_account(self, email="traveller@example.com"):
        account = HarnessAccount(email=email, full_name="Traveller")
        self.db.add(account)
        self.db.commit()
        return account

    # -- helpers ----------------------------------------------------------
    def _fresh(self, model, row_id):
        """Reload a row from the database, bypassing any stale identity map."""
        self.db.expunge_all()
        return self.db.query(model).filter(model.id == row_id).first()


class ForeignKeyPragmaTests(ForeignKeyHarnessBase):
    def test_foreign_key_enforcement_is_enabled(self):
        self.assertEqual(self.db.execute(text("PRAGMA foreign_keys")).scalar(), 1)


class RestrictBehaviorTests(ForeignKeyHarnessBase):
    def test_restrict_blocks_parent_delete_and_preserves_child(self):
        package = self.seed_package()
        booking = HarnessBooking(package_id=package.id)
        self.db.add(booking)
        self.db.commit()
        # Capture plain ids: rollback below expires the ORM instances.
        package_id, booking_id = package.id, booking.id

        self.db.delete(package)
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()

        self.assertIsNotNone(self._fresh(HarnessPackage, package_id))
        retained_booking = self._fresh(HarnessBooking, booking_id)
        self.assertIsNotNone(retained_booking)
        self.assertEqual(retained_booking.package_id, package_id)

    def test_restrict_still_blocks_even_with_a_cascade_sibling(self):
        package = self.seed_package()
        booking = HarnessBooking(package_id=package.id)
        favorite = HarnessFavorite(package_id=package.id)
        self.db.add_all([booking, favorite])
        self.db.commit()
        package_id, booking_id, favorite_id = package.id, booking.id, favorite.id

        self.db.delete(package)
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()

        # Nothing was removed: a CASCADE sibling must not let the RESTRICT child
        # be bypassed.
        self.assertIsNotNone(self._fresh(HarnessPackage, package_id))
        self.assertIsNotNone(self._fresh(HarnessBooking, booking_id))
        self.assertIsNotNone(self._fresh(HarnessFavorite, favorite_id))


class SetNullBehaviorTests(ForeignKeyHarnessBase):
    def test_set_null_clears_fk_and_retains_child(self):
        package = self.seed_package()
        conversation = HarnessConversation(package_id=package.id)
        self.db.add(conversation)
        self.db.commit()

        self.db.delete(package)
        self.db.commit()

        self.assertIsNone(self._fresh(HarnessPackage, package.id))
        retained = self._fresh(HarnessConversation, conversation.id)
        self.assertIsNotNone(retained)
        self.assertIsNone(retained.package_id)


class CascadeBehaviorTests(ForeignKeyHarnessBase):
    def test_cascade_deletes_only_the_disposable_child(self):
        package = self.seed_package()
        favorite = HarnessFavorite(package_id=package.id)
        conversation = HarnessConversation(package_id=package.id)
        self.db.add_all([favorite, conversation])
        self.db.commit()

        self.db.delete(package)
        self.db.commit()

        self.assertIsNone(self._fresh(HarnessPackage, package.id))
        # The CASCADE child is gone...
        self.assertIsNone(self._fresh(HarnessFavorite, favorite.id))
        # ...but the SET NULL child is retained, only its FK is cleared.
        retained = self._fresh(HarnessConversation, conversation.id)
        self.assertIsNotNone(retained)
        self.assertIsNone(retained.package_id)


class SoftDeleteAnonymizationTests(ForeignKeyHarnessBase):
    """Policy: history-critical rows are retained, never physically deleted.

    Soft deletion sets a status flag and a timestamp; anonymization scrubs PII.
    Neither issues a ``DELETE``, so RESTRICT-guarded history survives.
    """

    def test_soft_delete_preserves_history_critical_records(self):
        account = self.seed_account()
        history = HarnessAccountHistory(user_id=account.id, amount=250)
        self.db.add(history)
        self.db.commit()

        # Application-level soft delete: status flag + timestamp, no DELETE.
        account.status = "deleted"
        account.deleted_at = NOW
        self.db.commit()

        stored_account = self._fresh(HarnessAccount, account.id)
        self.assertIsNotNone(stored_account)
        self.assertEqual(stored_account.status, "deleted")
        self.assertIsNotNone(stored_account.deleted_at)

        retained_history = self._fresh(HarnessAccountHistory, history.id)
        self.assertIsNotNone(retained_history)
        self.assertEqual(retained_history.user_id, account.id)
        self.assertEqual(retained_history.amount, 250)

    def test_anonymization_preserves_history_critical_records(self):
        account = self.seed_account(email="real.person@example.com")
        history = HarnessAccountHistory(user_id=account.id, amount=99)
        self.db.add(history)
        self.db.commit()

        # Anonymization: PII scrubbed to neutral placeholders, row retained.
        account.email = "deleted-user@example.invalid"
        account.full_name = "Deleted user"
        account.status = "deleted"
        self.db.commit()

        stored_account = self._fresh(HarnessAccount, account.id)
        self.assertIsNotNone(stored_account)
        self.assertEqual(stored_account.email, "deleted-user@example.invalid")
        self.assertEqual(stored_account.full_name, "Deleted user")

        retained_history = self._fresh(HarnessAccountHistory, history.id)
        self.assertIsNotNone(retained_history)
        self.assertEqual(retained_history.user_id, account.id)

    def test_history_reference_blocks_permanent_delete(self):
        account = self.seed_account()
        self.db.add(HarnessAccountHistory(user_id=account.id, amount=1))
        self.db.commit()

        self.db.delete(account)
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()

        self.assertIsNotNone(self._fresh(HarnessAccount, account.id))


if __name__ == "__main__":
    unittest.main(verbosity=2)
