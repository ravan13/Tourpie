"""Focused tests for startup database resilience (Task 33).

Verifies that:
  * ``DATABASE_CONNECT_TIMEOUT`` defaults to 5 seconds, honours a valid override, and
    falls back safely (with a warning) for invalid values.
  * PostgreSQL ``connect_args`` carry ``connect_timeout`` while SQLite receives no
    PostgreSQL-only connect argument.
  * A SQLAlchemy ``OperationalError`` during admin bootstrap becomes a clear,
    credential-free ``RuntimeError``, with rollback and session cleanup preserved.
  * ``_ensure_columns()`` logs schema back-fill failures without exposing the raw
    exception, SQL text, credentials or the connection URL.

Nothing connects to a database: ``app.main`` is imported with schema bootstrapping
disabled, and ``SessionLocal`` / ``engine`` are replaced with scripted fakes.

Run with:
    backend/.venv/Scripts/python.exe tests/test_startup_db_resilience.py
"""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import (  # noqa: E402
    DEFAULT_DB_CONNECT_TIMEOUT,
    coerce_connect_timeout,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
STRONG_KEY = "8fJ2pQ7wZ1nR4tY6uM0bV3xC5dS9gH2kL7aN4eW8qT1zB6vD0"

# Pinned so a developer's .env or shell cannot influence a probe: dotenv loads with
# ``override=False``, so any key already present here wins.
_PINNED_KEYS = (
    "TOURPIE_ENV",
    "ENVIRONMENT",
    "ENV",
    "DATABASE_URL",
    "DATABASE_SSLMODE",
    "DATABASE_SSLROOTCERT",
    "DATABASE_CONNECT_TIMEOUT",
)

_CONNECT_ARGS_PROBE = (
    "import json\n"
    "import app.database as d\n"
    "print('ARGS=' + json.dumps(d.DATABASE_CONNECT_ARGS, sort_keys=True))\n"
    "print('TIMEOUT=' + json.dumps(d.DB_CONNECT_TIMEOUT))"
)

# A driver error that carries the kind of detail that must never reach the logs or the
# public startup message: host, port, database name and password.
_STARTUP_SCRIPT = r'''
import json
import os

import app.main as m
from sqlalchemy.exc import OperationalError

SECRET = "sup3r-s3cret-password"
DRIVER_DETAIL = "could not connect to server: host=db port=5432 dbname=tourpie password=" + SECRET


class ExplodingQuery:
    def filter(self, *args, **kwargs):
        return self

    def params(self, **kwargs):
        return self

    def first(self):
        raise OperationalError("SELECT 1", {}, Exception(DRIVER_DETAIL))


class FakeSession:
    def __init__(self):
        self.closed = False
        self.rollback_calls = 0

    def query(self, model):
        return ExplodingQuery()

    def rollback(self):
        self.rollback_calls += 1

    def close(self):
        self.closed = True


created = []


def factory():
    session = FakeSession()
    created.append(session)
    return session


m.SessionLocal = factory
m._is_prod = True
os.environ["DEFAULT_ADMIN_EMAIL"] = "admin@example.com"
os.environ["DEFAULT_ADMIN_PASSWORD"] = "StrongPass1"

out = {"raised": None, "message": "", "closed": None, "rollback_calls": 0}
try:
    m.create_default_admin()
except BaseException as exc:
    out["raised"] = type(exc).__name__
    out["message"] = str(exc)

session = created[0] if created else None
if session is not None:
    out["closed"] = session.closed
    out["rollback_calls"] = session.rollback_calls

print("RESULT=" + json.dumps(out, sort_keys=True))
'''

_ENSURE_COLUMNS_SCRIPT = r'''
import json
import logging

import app.main as m

SECRET = "sup3r-s3cret-password"
DRIVER_DETAIL = "connection to server at db port 5432 failed password=" + SECRET

records = []


class Capture(logging.Handler):
    def emit(self, record):
        records.append(record.getMessage())


logger = logging.getLogger("app.main")
logger.addHandler(Capture())
logger.setLevel(logging.WARNING)


class ExplodingEngine:
    def begin(self):
        raise RuntimeError(DRIVER_DETAIL)

    def connect(self):
        raise RuntimeError(DRIVER_DETAIL)


m.engine = ExplodingEngine()
m._ensure_columns()

print("RESULT=" + json.dumps({"records": records}, sort_keys=True))
'''


def _base_env():
    env = dict(os.environ)
    for key in _PINNED_KEYS:
        env[key] = ""
    env["ENV"] = "development"
    return env


def run_connect_args_probe(env_overrides=None):
    """Import app.database in a fresh interpreter with a deterministic environment."""
    env = _base_env()
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", _CONNECT_ARGS_PROBE],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
    )


def run_main_probe(script):
    """Import app.main in a fresh interpreter (no schema bootstrap, no connection)."""
    env = _base_env()
    env["TOURPIE_ENV"] = ""
    env["ENV"] = ""
    env["ENVIRONMENT"] = "development"
    env["SECRET_KEY"] = STRONG_KEY
    env["TOURPIE_AUTO_SCHEMA"] = "0"
    env["EMAIL_DEBUG_TO_CONSOLE"] = "0"
    env["SMS_DEBUG_TO_CONSOLE"] = "0"
    env["AUTH_DEBUG_DELIVERY"] = "0"
    env["AUTH_DEBUG_OTP"] = "0"
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
    )


def _line_value(result, prefix):
    for line in result.stdout.splitlines():
        if line.startswith(prefix):
            return json.loads(line[len(prefix):])
    raise AssertionError(
        "probe produced no {!r} line; stderr={!r}".format(prefix, result.stderr)
    )


class ConnectTimeoutConfigTests(unittest.TestCase):
    """Unit coverage for the timeout coercion helper."""

    def test_default_is_five_seconds(self):
        self.assertEqual(DEFAULT_DB_CONNECT_TIMEOUT, 5)

    def test_blank_value_falls_back_to_default(self):
        for blank in ("", None, "   "):
            self.assertEqual(coerce_connect_timeout(blank, 5, name="X"), 5)

    def test_valid_positive_integer_is_used(self):
        self.assertEqual(coerce_connect_timeout("7", 5, name="X"), 7)
        self.assertEqual(coerce_connect_timeout("  30  ", 5, name="X"), 30)

    def test_zero_and_negative_fall_back_to_default(self):
        self.assertEqual(coerce_connect_timeout("0", 5, name="X"), 5)
        self.assertEqual(coerce_connect_timeout("-1", 5, name="X"), 5)
        self.assertEqual(coerce_connect_timeout("-999", 5, name="X"), 5)

    def test_non_numeric_value_falls_back_to_default(self):
        for bad in ("abc", "5.5", "1e3", "10x", "0x10"):
            self.assertEqual(coerce_connect_timeout(bad, 3, name="X"), 3)


class ConnectArgsWiringTests(unittest.TestCase):
    """End-to-end wiring of connect_args through module import."""

    def test_postgres_connect_args_include_connect_timeout(self):
        result = run_connect_args_probe()
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        args = _line_value(result, "ARGS=")
        self.assertEqual(args.get("connect_timeout"), 5)
        self.assertEqual(args.get("sslmode"), "prefer")
        self.assertEqual(_line_value(result, "TIMEOUT="), 5)

    def test_valid_custom_timeout_is_applied(self):
        result = run_connect_args_probe({"DATABASE_CONNECT_TIMEOUT": "11"})
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(_line_value(result, "ARGS=").get("connect_timeout"), 11)
        self.assertEqual(_line_value(result, "TIMEOUT="), 11)

    def test_invalid_timeout_falls_back_with_warning(self):
        result = run_connect_args_probe({"DATABASE_CONNECT_TIMEOUT": "abc"})
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(_line_value(result, "ARGS=").get("connect_timeout"), 5)
        self.assertEqual(_line_value(result, "TIMEOUT="), 5)
        self.assertIn("DATABASE_CONNECT_TIMEOUT", result.stderr)

    def test_zero_timeout_falls_back_with_warning(self):
        result = run_connect_args_probe({"DATABASE_CONNECT_TIMEOUT": "0"})
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(_line_value(result, "TIMEOUT="), 5)
        self.assertIn("DATABASE_CONNECT_TIMEOUT", result.stderr)

    def test_sqlite_receives_no_postgresql_specific_args(self):
        result = run_connect_args_probe({"DATABASE_URL": "sqlite://"})
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(_line_value(result, "ARGS="), {})


class StartupDatabaseFailureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proc = run_main_probe(_STARTUP_SCRIPT)
        cls.data = None
        for line in cls.proc.stdout.splitlines():
            if line.startswith("RESULT="):
                cls.data = json.loads(line[len("RESULT="):])
        if cls.data is None:
            raise AssertionError(
                "probe failed (rc={}):\n{}".format(cls.proc.returncode, cls.proc.stderr)
            )

    def test_operational_error_becomes_clear_runtime_error(self):
        self.assertEqual(self.data["raised"], "RuntimeError")
        self.assertIn("unreachable", self.data["message"].lower())

    def test_public_message_exposes_no_driver_details(self):
        message = self.data["message"]
        self.assertNotIn("sup3r", message)
        self.assertNotIn("5432", message)
        self.assertNotIn("could not connect", message)
        self.assertNotIn("://", message)

    def test_failure_log_exposes_no_driver_details(self):
        stderr = self.proc.stderr
        self.assertNotIn("sup3r", stderr)
        self.assertNotIn("5432", stderr)
        self.assertNotIn("could not connect", stderr)
        self.assertIn("admin bootstrap aborted", stderr)

    def test_rollback_and_session_cleanup_preserved(self):
        self.assertTrue(self.data["closed"])
        self.assertGreaterEqual(self.data["rollback_calls"], 1)


class EnsureColumnsLoggingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proc = run_main_probe(_ENSURE_COLUMNS_SCRIPT)
        cls.data = None
        for line in cls.proc.stdout.splitlines():
            if line.startswith("RESULT="):
                cls.data = json.loads(line[len("RESULT="):])
        if cls.data is None:
            raise AssertionError(
                "probe failed (rc={}):\n{}".format(cls.proc.returncode, cls.proc.stderr)
            )

    def test_failure_is_logged_as_a_warning(self):
        records = self.data["records"]
        self.assertTrue(records, "a failed back-fill must be logged, not swallowed")
        self.assertTrue(
            any("back-fill" in message for message in records),
            msg="logs were: {!r}".format(records),
        )

    def test_logs_expose_no_exception_details(self):
        joined = " ".join(self.data["records"])
        self.assertNotIn("sup3r", joined)
        self.assertNotIn("5432", joined)
        self.assertNotIn("connection to server", joined)
        self.assertNotIn("RuntimeError", joined)
        self.assertNotIn("ALTER TABLE", joined)
        self.assertNotIn("://", joined)

    def test_warning_does_not_propagate_failure(self):
        self.assertEqual(self.proc.returncode, 0, msg=self.proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
