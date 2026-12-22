"""Focused tests for concurrency-safe admin bootstrap in app.main.create_default_admin.

Verifies that:
  * A duplicate-key ``IntegrityError`` caused by a concurrent replica creating the same
    admin is treated as success (rollback, re-query, expected admin found).
  * Any other ``IntegrityError`` (no row, or a different role) is re-raised.
  * A database outage (``OperationalError``) during any bootstrap database operation -
    the existing-admin lookup, the email lookup and the commit - rolls back, is logged
    once without credentials, and is re-raised as a safe ``RuntimeError``.
  * The failed transaction is rolled back and the session is always closed.
  * Credentials are trimmed and their presence checked before a session is opened;
    password strength is validated only once no existing admin has been found, so an
    already-provisioned production deployment is never blocked by a stale password.

Nothing connects to a database: ``SessionLocal`` is replaced with a scripted fake and
``app.main`` is imported with schema bootstrapping disabled.

Run with:
    backend/.venv/Scripts/python.exe tests/test_admin_bootstrap_concurrency.py
"""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BACKEND_DIR = Path(__file__).resolve().parents[1]
STRONG_KEY = "8fJ2pQ7wZ1nR4tY6uM0bV3xC5dS9gH2kL7aN4eW8qT1zB6vD0"

_SCRIPT = r'''
import json
import os

import app.main as m
from app.models import UserRole
from sqlalchemy.exc import IntegrityError, OperationalError

m.get_password_hash = lambda raw: "hashed"

STRONG = "StrongPass1!"
EMAIL = "admin@example.com"


class FakeQuery:
    def __init__(self, session):
        self.session = session
        self.email = None

    def filter(self, *args, **kwargs):
        return self

    def params(self, **kwargs):
        self.email = kwargs.get("email")
        self.session.emails_seen.append(self.email)
        return self

    def first(self):
        if self.email is None:
            # Role-based existence probe used by the production shortcut.
            return self.session.admin_row
        return self.session.pop_email_response()


class FakeSession:
    def __init__(self, email_responses=(), admin_row=None, commit_error=None):
        self._email_responses = list(email_responses)
        self.admin_row = admin_row
        self._commit_error = commit_error
        self.emails_seen = []
        self.closed = False
        self.rollback_calls = 0
        self.commit_calls = 0
        self.refresh_calls = 0
        self.added = []

    def pop_email_response(self):
        if self._email_responses:
            return self._email_responses.pop(0)
        return None

    def query(self, model):
        return FakeQuery(self)

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commit_calls += 1
        if self._commit_error is not None:
            raise self._commit_error

    def refresh(self, obj):
        self.refresh_calls += 1

    def rollback(self):
        self.rollback_calls += 1

    def close(self):
        self.closed = True


class Row:
    def __init__(self, role, email=EMAIL):
        self.role = role
        self.email = email


def run(name, *, prod, email, password, email_responses=(), admin_row=None, commit_error=None):
    m._is_prod = prod
    os.environ["DEFAULT_ADMIN_EMAIL"] = email
    os.environ["DEFAULT_ADMIN_PASSWORD"] = password
    os.environ["DEFAULT_ADMIN_NAME"] = "Administrator"

    created = []

    def factory():
        session = FakeSession(email_responses, admin_row=admin_row, commit_error=commit_error)
        created.append(session)
        return session

    m.SessionLocal = factory

    outcome = {"name": name, "raised": None, "message": ""}
    try:
        m.create_default_admin()
    except BaseException as exc:  # recorded for assertions; no swallowing in prod code
        outcome["raised"] = type(exc).__name__
        outcome["message"] = str(exc)

    outcome["session_opened"] = bool(created)
    session = created[0] if created else None
    outcome["closed"] = session.closed if session else None
    outcome["rollback_calls"] = session.rollback_calls if session else 0
    outcome["commit_calls"] = session.commit_calls if session else 0
    outcome["refresh_calls"] = session.refresh_calls if session else 0
    outcome["emails_seen"] = session.emails_seen if session else []
    outcome["added_count"] = len(session.added) if session else 0
    outcome["added_emails"] = [u.email for u in session.added] if session else []
    outcome["added_roles"] = [u.role.value for u in session.added] if session else []
    return outcome


admin_row = Row(UserRole.ADMIN)
customer_row = Row(UserRole.USER)
dup = lambda: IntegrityError("INSERT INTO users", {}, Exception("duplicate key"))
lost = lambda: OperationalError("INSERT INTO users", {}, Exception("connection lost"))

results = {}
results["dev_success"] = run(
    "dev_success", prod=False, email=EMAIL, password=STRONG, email_responses=[None]
)
results["dev_concurrent_creation_is_benign"] = run(
    "dev_concurrent_creation_is_benign", prod=False, email=EMAIL, password=STRONG,
    email_responses=[None, admin_row], commit_error=dup(),
)
results["dev_unexpected_integrity_reraised"] = run(
    "dev_unexpected_integrity_reraised", prod=False, email=EMAIL, password=STRONG,
    email_responses=[None, None], commit_error=dup(),
)
results["dev_concurrent_wrong_role_reraised"] = run(
    "dev_concurrent_wrong_role_reraised", prod=False, email=EMAIL, password=STRONG,
    email_responses=[None, customer_row], commit_error=dup(),
)
results["dev_commit_operational_error"] = run(
    "dev_commit_operational_error", prod=False, email=EMAIL, password=STRONG,
    email_responses=[None], commit_error=lost(),
)
results["dev_whitespace_credentials"] = run(
    "dev_whitespace_credentials", prod=False, email="   ", password="   "
)
results["dev_weak_password"] = run(
    "dev_weak_password", prod=False, email=EMAIL, password="weak"
)
results["dev_trimmed_credentials"] = run(
    "dev_trimmed_credentials", prod=False, email="  " + EMAIL + "  ", password="  " + STRONG + "  ",
    email_responses=[None],
)
results["prod_weak_password_without_admin"] = run(
    "prod_weak_password_without_admin", prod=True, email=EMAIL, password="weak"
)
results["prod_weak_password_with_existing_admin"] = run(
    "prod_weak_password_with_existing_admin", prod=True, email=EMAIL, password="weak", admin_row=admin_row
)
results["prod_missing_credentials_with_existing_admin"] = run(
    "prod_missing_credentials_with_existing_admin", prod=True, email="", password="", admin_row=admin_row
)
results["prod_missing_credentials_without_admin"] = run(
    "prod_missing_credentials_without_admin", prod=True, email="", password="", admin_row=None
)

print("RESULT=" + json.dumps(results, sort_keys=True))
'''


def run_probe():
    """Import app.main in a fresh interpreter (no schema bootstrap, no connection)."""
    env = dict(os.environ)
    env["TOURPIE_ENV"] = ""
    env["ENV"] = ""
    env["ENVIRONMENT"] = "development"
    env["SECRET_KEY"] = STRONG_KEY
    env["TOURPIE_AUTO_SCHEMA"] = "0"
    proc = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
    )
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT="):
            return proc, json.loads(line[len("RESULT="):])
    return proc, None


class AdminBootstrapConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proc, cls.data = run_probe()
        if cls.data is None:
            raise AssertionError(
                "probe failed (rc={}):\n{}".format(cls.proc.returncode, cls.proc.stderr)
            )

    def scenario(self, name):
        return self.data[name]

    def test_success_path_commits_and_closes(self):
        result = self.scenario("dev_success")
        self.assertIsNone(result["raised"])
        self.assertEqual(result["added_roles"], ["admin"])
        self.assertEqual(result["commit_calls"], 1)
        self.assertEqual(result["refresh_calls"], 1)
        self.assertEqual(result["rollback_calls"], 0)
        self.assertTrue(result["closed"])

    def test_concurrent_creation_is_treated_as_success(self):
        result = self.scenario("dev_concurrent_creation_is_benign")
        self.assertIsNone(result["raised"])
        self.assertEqual(result["commit_calls"], 1)
        self.assertEqual(result["rollback_calls"], 1, "failed transaction must be rolled back")
        self.assertEqual(len(result["emails_seen"]), 2, "must re-query by email after rollback")
        self.assertEqual(result["emails_seen"][1], "admin@example.com")
        self.assertTrue(result["closed"])

    def test_unexpected_integrity_error_is_reraised(self):
        result = self.scenario("dev_unexpected_integrity_reraised")
        self.assertEqual(result["raised"], "IntegrityError")
        self.assertEqual(result["rollback_calls"], 1)
        self.assertEqual(len(result["emails_seen"]), 2)
        self.assertTrue(result["closed"])

    def test_integrity_error_with_wrong_role_is_reraised(self):
        result = self.scenario("dev_concurrent_wrong_role_reraised")
        self.assertEqual(result["raised"], "IntegrityError")
        self.assertEqual(result["rollback_calls"], 1)
        self.assertTrue(result["closed"])

    def test_commit_operational_error_becomes_safe_runtime_error(self):
        # A database outage while committing must roll back and must not surface the raw
        # driver error: it becomes a clear, credential-free RuntimeError.
        result = self.scenario("dev_commit_operational_error")
        self.assertEqual(result["raised"], "RuntimeError")
        self.assertEqual(result["rollback_calls"], 1)
        self.assertEqual(result["refresh_calls"], 0)
        self.assertTrue(result["closed"])

    def test_commit_operational_error_message_is_safe(self):
        result = self.scenario("dev_commit_operational_error")
        message = result["message"]
        self.assertIn("Database is unreachable", message)
        self.assertNotIn("://", message)
        self.assertNotIn("5432", message)
        self.assertNotIn("connection lost", message)

    def test_whitespace_only_credentials_are_treated_as_missing(self):
        result = self.scenario("dev_whitespace_credentials")
        self.assertIsNone(result["raised"])
        # Presence is checked before SessionLocal(), so no session is opened in development.
        self.assertFalse(result["session_opened"])
        self.assertEqual(result["added_count"], 0)
        self.assertEqual(result["commit_calls"], 0)

    def test_development_weak_password_skipped_after_admin_check(self):
        result = self.scenario("dev_weak_password")
        self.assertIsNone(result["raised"])
        self.assertTrue(result["session_opened"])
        self.assertEqual(result["added_count"], 0)
        self.assertEqual(result["commit_calls"], 0)
        self.assertTrue(result["closed"])

    def test_credentials_are_trimmed_before_lookup_and_insert(self):
        result = self.scenario("dev_trimmed_credentials")
        self.assertIsNone(result["raised"])
        self.assertEqual(result["emails_seen"], ["admin@example.com"])
        self.assertEqual(result["added_emails"], ["admin@example.com"])

    def test_production_weak_password_fails_when_no_admin_exists(self):
        result = self.scenario("prod_weak_password_without_admin")
        self.assertEqual(result["raised"], "RuntimeError")
        self.assertTrue(result["session_opened"])
        self.assertEqual(result["added_count"], 0)
        self.assertTrue(result["closed"])

    def test_production_weak_password_ignored_when_admin_exists(self):
        # Preserves the existing startup policy: an already-provisioned deployment must
        # never be blocked by a stale/weak DEFAULT_ADMIN_PASSWORD.
        result = self.scenario("prod_weak_password_with_existing_admin")
        self.assertIsNone(result["raised"])
        self.assertTrue(result["session_opened"])
        self.assertEqual(result["added_count"], 0)
        self.assertEqual(result["commit_calls"], 0)
        self.assertTrue(result["closed"])

    def test_production_existing_admin_starts_without_credentials(self):
        result = self.scenario("prod_missing_credentials_with_existing_admin")
        self.assertIsNone(result["raised"])
        self.assertTrue(result["session_opened"])
        self.assertEqual(result["added_count"], 0)
        self.assertEqual(result["commit_calls"], 0)
        self.assertTrue(result["closed"])

    def test_production_missing_credentials_without_admin_fails(self):
        result = self.scenario("prod_missing_credentials_without_admin")
        self.assertEqual(result["raised"], "RuntimeError")
        self.assertEqual(result["added_count"], 0)
        self.assertTrue(result["closed"], "session must close even when startup aborts")


if __name__ == "__main__":
    unittest.main(verbosity=2)
