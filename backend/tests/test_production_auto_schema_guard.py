"""Focused tests for the production auto-schema guard in ``app.main``.

Verifies that:
  * Production never runs ``Base.metadata.create_all()`` or ``_ensure_columns()``.
  * Setting ``TOURPIE_AUTO_SCHEMA=1`` in production fails fast at import with a clear,
    credential-free ``RuntimeError``.
  * Non-enabling values (``0``, blank, ``false``) in production are tolerated and still
    leave automatic schema changes disabled.
  * Development/test behaviour is preserved (auto-schema on by default, an explicit
    value wins).

No database is required: the probe replaces ``app.database.engine`` with a stub that
raises if anything ever tries to open a connection, and spies on
``Base.metadata.create_all`` before importing ``app.main``.

Run with:
    backend/.venv/Scripts/python.exe tests/test_production_auto_schema_guard.py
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
SECRET_SENTINEL = "sup3r-s3cret-password-value"
DATABASE_URL_SENTINEL = "postgresql+psycopg2://user:{}@db.internal:5432/tourpie".format(
    SECRET_SENTINEL
)

_UNSET = object()

# The probe stubs the engine so any connection attempt is recorded instead of
# touching a real database. ``app.database`` is imported first (safe: it only builds
# an Engine object), then its ``engine`` and ``Base.metadata.create_all`` are replaced
# before ``app.main`` - which performs the import-time schema work - is imported.
_SCRIPT = r'''
import json

import app.database as db

record = {"create_all": 0, "engine_begin": 0}


def _spy_create_all(*args, **kwargs):
    record["create_all"] += 1


class _FakeEngine:
    def begin(self):
        record["engine_begin"] += 1
        raise RuntimeError("unexpected database connection")


db.Base.metadata.create_all = _spy_create_all
db.engine = _FakeEngine()

result = {"imported": True, "auto_schema": None, "error": None, "message": ""}
try:
    import app.main as m
    result["auto_schema"] = bool(m._auto_schema)
except BaseException as exc:
    result["imported"] = False
    result["error"] = type(exc).__name__
    result["message"] = str(exc)

result["create_all_calls"] = record["create_all"]
result["engine_begin_calls"] = record["engine_begin"]
print("RESULT=" + json.dumps(result, sort_keys=True))
'''


def run_probe(*, auto_schema=_UNSET, environment="development"):
    """Import ``app.main`` in a fresh interpreter and return its observed behaviour."""
    env = dict(os.environ)
    env["TOURPIE_ENV"] = ""
    env["ENV"] = ""
    env["ENVIRONMENT"] = environment
    env["SECRET_KEY"] = STRONG_KEY
    env["DATABASE_URL"] = DATABASE_URL_SENTINEL
    # Production import asserts these debug flags are off; disable them so the probe
    # reaches the auto-schema guard rather than tripping an unrelated auth check.
    env["EMAIL_DEBUG_TO_CONSOLE"] = "0"
    env["SMS_DEBUG_TO_CONSOLE"] = "0"
    env["AUTH_DEBUG_DELIVERY"] = "0"
    env["AUTH_DEBUG_OTP"] = "0"
    env.pop("TOURPIE_AUTO_SCHEMA", None)
    if auto_schema is not _UNSET:
        env["TOURPIE_AUTO_SCHEMA"] = auto_schema
    proc = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
    )
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT="):
            return json.loads(line[len("RESULT="):])
    raise AssertionError(
        "probe failed (rc={}):\nstdout={}\nstderr={}".format(
            proc.returncode, proc.stdout, proc.stderr
        )
    )


class ProductionAutoSchemaGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prod_default = run_probe(environment="production")
        cls.prod_override = run_probe(auto_schema="1", environment="production")
        cls.prod_disabled = run_probe(auto_schema="0", environment="production")
        cls.prod_blank = run_probe(auto_schema="", environment="production")
        cls.dev_default = run_probe(environment="development")
        cls.dev_enabled = run_probe(auto_schema="1", environment="development")
        cls.dev_disabled = run_probe(auto_schema="0", environment="development")

    # --- Production -----------------------------------------------------------
    def test_production_default_disables_auto_schema(self):
        result = self.prod_default
        self.assertTrue(result["imported"], msg=result["message"])
        self.assertFalse(result["auto_schema"])
        self.assertEqual(result["create_all_calls"], 0)
        self.assertEqual(result["engine_begin_calls"], 0)

    def test_production_override_is_rejected_at_import(self):
        result = self.prod_override
        self.assertFalse(result["imported"], "TOURPIE_AUTO_SCHEMA=1 must fail fast in production")
        self.assertEqual(result["error"], "RuntimeError")
        self.assertIn("TOURPIE_AUTO_SCHEMA", result["message"])
        # Nothing must run before the guard fires.
        self.assertEqual(result["create_all_calls"], 0)
        self.assertEqual(result["engine_begin_calls"], 0)

    def test_production_rejection_error_is_credential_free(self):
        message = self.prod_override["message"]
        self.assertNotIn(SECRET_SENTINEL, message)
        self.assertNotIn("://", message)

    def test_production_non_enabling_values_are_tolerated(self):
        for label, result in (("0", self.prod_disabled), ("blank", self.prod_blank)):
            with self.subTest(value=label):
                self.assertTrue(result["imported"], msg=result["message"])
                self.assertFalse(result["auto_schema"])
                self.assertEqual(result["create_all_calls"], 0)
                self.assertEqual(result["engine_begin_calls"], 0)

    # --- Development ----------------------------------------------------------
    def test_development_default_enables_auto_schema(self):
        result = self.dev_default
        self.assertTrue(result["imported"], msg=result["message"])
        self.assertTrue(result["auto_schema"])
        self.assertEqual(result["create_all_calls"], 1)

    def test_development_override_enables_auto_schema(self):
        result = self.dev_enabled
        self.assertTrue(result["imported"], msg=result["message"])
        self.assertTrue(result["auto_schema"])
        self.assertEqual(result["create_all_calls"], 1)

    def test_development_override_disables_auto_schema(self):
        result = self.dev_disabled
        self.assertTrue(result["imported"], msg=result["message"])
        self.assertFalse(result["auto_schema"])
        self.assertEqual(result["create_all_calls"], 0)
        self.assertEqual(result["engine_begin_calls"], 0)

    # --- Import safety --------------------------------------------------------
    def test_import_never_opens_a_connection_when_schema_is_disabled(self):
        for label, result in (
            ("prod_default", self.prod_default),
            ("prod_disabled", self.prod_disabled),
            ("prod_blank", self.prod_blank),
            ("dev_disabled", self.dev_disabled),
        ):
            with self.subTest(scenario=label):
                self.assertEqual(
                    result["engine_begin_calls"],
                    0,
                    "importing app.main must not connect to a database",
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
