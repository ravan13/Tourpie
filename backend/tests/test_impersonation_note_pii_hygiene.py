"""Focused tests for impersonation-note PII hygiene (Privacy Phase 2B-6c-2).

The ``admin_impersonate`` audit entry used to embed both accounts' raw email
addresses in the free-text ``note``. Phase 2B-6c-2 references accounts by their
stable ids instead, while keeping the audit event (action, entity references,
session id, timestamps) fully intact.

These tests also pin that *unrelated* moderation notes remain untouched: a ban
reason is arbitrary admin free text and is still stored verbatim (emails and
all), proving the change is scoped to the impersonation note only.

Run with:
    backend/.venv/Scripts/python.exe tests/test_impersonation_note_pii_hygiene.py
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import moderation, users  # noqa: E402

PASSWORD = "StrongPass1"


class FakeRequest:
    def __init__(self, ip="198.51.100.7", user_agent="pytest-agent"):
        self.headers = {"user-agent": user_agent, "x-forwarded-for": ip}
        self.client = types.SimpleNamespace(host=ip)


class NoteHygieneBase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.db = Session(bind=engine)
        self.addCleanup(self.db.close)
        self.admin = self.seed_user("admin.actor@example.com", models.UserRole.ADMIN)

    def seed_user(self, email, role=models.UserRole.USER, agency_id=None):
        user = models.User(
            email=email,
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name=email.split("@")[0],
            role=role,
            agency_id=agency_id,
            is_verified=True,
            is_email_verified=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def impersonate(self, target):
        return users.admin_impersonate(
            FakeRequest(),
            schemas.AdminImpersonateRequest(role="user", user_id=target.id),
            current_user=self.admin,
            db=self.db,
        )

    def logs(self, reason=None):
        query = self.db.query(models.ModerationLog)
        if reason is not None:
            query = query.filter(models.ModerationLog.reason == reason)
        return query.all()


class ImpersonationNoteTests(NoteHygieneBase):
    def test_note_contains_both_user_ids(self):
        target = self.seed_user("customer.one@example.com")
        self.impersonate(target)

        note = self.logs(reason="admin_impersonate")[0].note
        self.assertIn(f"#{self.admin.id}", note)
        self.assertIn(f"#{target.id}", note)

    def test_note_contains_neither_email_address(self):
        target = self.seed_user("customer.two@example.com")
        self.impersonate(target)

        note = self.logs(reason="admin_impersonate")[0].note
        self.assertNotIn(self.admin.email, note)
        self.assertNotIn(target.email, note)
        self.assertNotIn("@", note, "no raw email address may remain in the note")

    def test_audit_event_and_metadata_remain_intact(self):
        target = self.seed_user("customer.three@example.com")
        response = self.impersonate(target)
        session_id = auth.decode_access_token(response["access_token"])["sid"]

        row = self.logs(reason="admin_impersonate")[0]
        self.assertEqual(row.reason, "admin_impersonate")
        self.assertEqual(row.action, "impersonated")
        self.assertEqual(row.entity_type, "user")
        self.assertEqual(row.entity_id, target.id)
        self.assertEqual(row.user_id, target.id)
        self.assertEqual(row.reporter_user_id, self.admin.id)
        self.assertEqual(row.reviewed_by_user_id, self.admin.id)
        self.assertIsNotNone(row.reviewed_at)
        self.assertIsNotNone(row.created_at)
        self.assertIn(session_id, row.note)


class UnrelatedModerationNoteTests(NoteHygieneBase):
    def test_ban_reason_free_text_is_stored_verbatim(self):
        """Arbitrary admin moderation notes are not sanitized by this change."""
        target = self.seed_user("banned@example.com")
        reason = "spam reported by moderator@example.com"

        moderation.ban_user(
            user_id=target.id,
            body=schemas.ModerationUserBanRequest(reason=reason, duration_days=None),
            user=self.admin,
            db=self.db,
        )

        row = self.logs(reason="admin_ban")[0]
        self.assertEqual(row.note, reason)
        self.assertIn("moderator@example.com", row.note)


if __name__ == "__main__":
    unittest.main()
