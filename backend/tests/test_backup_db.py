"""Tests for scripts/backup_db.py (Task 37 - Step 2).

Hermetic: ``pg_dump``/``age`` are simulated by a fake command runner and the S3 client
is a fake - no network, no real tools, no production or staging database is touched.

Covers URL/env handling, secret redaction, checksum verification, failure handling and
retention safety (never prune before a verified upload).

Run with:
    backend/.venv/Scripts/python.exe tests/test_backup_db.py
"""

import base64
import hashlib
import io
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import backup_db  # noqa: E402
from backup_db import (  # noqa: E402
    BackupConfig,
    CommandError,
    ConfigError,
    SecretRedactor,
    StoredBackup,
    VerificationError,
)

DB_PASSWORD = "sup3rsecret"
DATABASE_URL = f"postgresql+psycopg2://tourpie_user:{DB_PASSWORD}@db.internal:5432/tourpie"
DUMP_BYTES = b"PGDUMP-CUSTOM-FORMAT-BYTES"


class FakeRunner:
    """Simulate pg_dump/age: record the command + env and materialise output files."""

    def __init__(self, *, write_bytes=DUMP_BYTES, fail_on=(), stderr=""):
        self.commands = []
        self.envs = []
        self._write = write_bytes
        self._fail_on = set(fail_on)
        self._stderr = stderr

    @staticmethod
    def _output_path(command):
        for flag in ("--file", "--output", "-o"):
            if flag in command:
                return command[command.index(flag) + 1]
        return None

    def __call__(self, command, env):
        self.commands.append(list(command))
        self.envs.append(dict(env))
        program = Path(command[0]).name
        if program in self._fail_on:
            return types.SimpleNamespace(returncode=1, stderr=self._stderr)
        output = self._output_path(command)
        if output:
            Path(output).write_bytes(self._write)
        return types.SimpleNamespace(returncode=0, stderr="")

    def all_arguments(self):
        return [argument for command in self.commands for argument in command]


class KeywordOnlyEnvRunner(FakeRunner):
    """Mirror :func:`subprocess.run`: ``env`` is keyword-only, never positional.

    The production command runner is ``subprocess.run``, whose second positional
    parameter is ``bufsize`` (not ``env``). Passing ``env`` positionally - the
    historical ``_run_command`` bug - would raise
    ``TypeError: bufsize must be an integer`` in production but be silently accepted
    by a fake that also takes ``env`` positionally. This runner makes ``env``
    keyword-only so such a regression fails loudly here instead.
    """

    def __call__(self, command, *, env=None):
        return super().__call__(command, env or {})


class FakeS3:
    """Minimal in-memory S3-compatible client.

    Emulates the server-side behaviours the verification relies on: an upload stores
    the object, a service-computed whole-object SHA-256 (``ChecksumSHA256``) and the
    caller-supplied metadata. ``corrupt_upload`` injects a byte flip that keeps the
    object size identical, so corruption can only be caught by checksum/content
    verification, never by the size check.
    """

    def __init__(self):
        self.uploaded = {}
        self.metadata = {}
        self.sizes = {}
        self.checksums = {}
        self.store = {}
        self.deleted_objects = []
        self.deleted_single = []
        self.list_page = []
        self.head_override = {}
        self.get_calls = []
        self.supports_checksum = True
        self.corrupt_upload = False

    @staticmethod
    def _corrupt(data):
        # Flip the final byte so the size is unchanged but the content differs.
        if not data:
            return b"X"
        return data[:-1] + bytes([data[-1] ^ 0xFF])

    def upload_file(self, Filename, Bucket, Key, ExtraArgs=None):
        data = Path(Filename).read_bytes()
        stored = self._corrupt(data) if self.corrupt_upload else data
        self.uploaded[Key] = data
        self.store[Key] = stored
        self.sizes[Key] = len(stored)
        self.metadata[Key] = (ExtraArgs or {}).get("Metadata", {})
        self.checksums[Key] = base64.b64encode(hashlib.sha256(stored).digest()).decode()

    def head_object(self, Bucket, Key, ChecksumMode=None):
        if Key in self.head_override:
            result = dict(self.head_override[Key])
        else:
            result = {"ContentLength": self.sizes[Key], "Metadata": self.metadata[Key]}
        if ChecksumMode == "ENABLED" and self.supports_checksum:
            result["ChecksumSHA256"] = self.checksums[Key]
        return result

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        return {"Contents": list(self.list_page), "IsTruncated": False}

    def delete_objects(self, Bucket, Delete):
        self.deleted_objects.extend(obj["Key"] for obj in Delete["Objects"])
        return {}

    def delete_object(self, Bucket, Key):
        self.deleted_single.append(Key)

    def get_object(self, Bucket, Key):
        self.get_calls.append((Bucket, Key))
        return {"Body": io.BytesIO(self.store[Key])}


def make_config(**overrides):
    values = dict(
        database_url=DATABASE_URL,
        s3_endpoint_url="https://acct.r2.cloudflarestorage.com",
        s3_bucket="tourpie-backups",
        s3_access_key_id="BACKUPACCESSKEY",
        s3_secret_access_key="backup-secret-value",
        age_recipient="age1qexamplepublicrecipient",
        s3_prefix="postgres/",
        retention_daily=7,
        retention_weekly=4,
        retention_monthly=6,
    )
    values.update(overrides)
    return BackupConfig(**values)


class UrlAndEnvTests(unittest.TestCase):
    def test_normalize_strips_driver_suffix(self):
        self.assertEqual(
            backup_db.normalize_postgres_url("postgresql+psycopg2://u:p@h/db"),
            "postgresql://u:p@h/db",
        )

    def test_parse_postgres_url_extracts_components(self):
        target = backup_db.parse_postgres_url(DATABASE_URL)
        self.assertEqual(target.host, "db.internal")
        self.assertEqual(target.port, "5432")
        self.assertEqual(target.user, "tourpie_user")
        self.assertEqual(target.password, DB_PASSWORD)
        self.assertEqual(target.database, "tourpie")

    def test_parse_requires_database_name(self):
        with self.assertRaises(ConfigError):
            backup_db.parse_postgres_url("postgresql://u:p@h:5432")

    def test_parse_rejects_non_postgres_scheme(self):
        with self.assertRaises(ConfigError):
            backup_db.parse_postgres_url("mysql://u:p@h/db")

    def test_libpq_environment_carries_credentials_via_env(self):
        env = backup_db.libpq_environment(DATABASE_URL)
        self.assertEqual(env["PGPASSWORD"], DB_PASSWORD)
        self.assertEqual(env["PGHOST"], "db.internal")
        self.assertEqual(env["PGUSER"], "tourpie_user")
        self.assertEqual(env["PGDATABASE"], "tourpie")

    def test_libpq_environment_translates_ssl_params(self):
        env = backup_db.libpq_environment(
            "postgresql://u:p@h:5432/db?sslmode=require&connect_timeout=7"
        )
        self.assertEqual(env["PGSSLMODE"], "require")
        self.assertEqual(env["PGCONNECT_TIMEOUT"], "7")

    def test_dump_command_never_exposes_credentials(self):
        runner = FakeRunner()
        config = make_config()
        with tempfile.TemporaryDirectory() as tmp:
            backup_db.dump_database(
                config, Path(tmp) / "d.dump", runner=runner, redactor=SecretRedactor(config.secrets)
            )
        self.assertTrue(runner.commands)
        joined = " ".join(runner.all_arguments())
        self.assertNotIn(DB_PASSWORD, joined)
        self.assertNotIn("postgresql://", joined)
        # Credentials reached the child only through the environment.
        self.assertEqual(runner.envs[0]["PGPASSWORD"], DB_PASSWORD)


class SecretRedactorTests(unittest.TestCase):
    def test_redacts_registered_secrets(self):
        redactor = SecretRedactor([DB_PASSWORD, "backup-secret-value"])
        message = f"failed connecting with {DB_PASSWORD} and backup-secret-value"
        out = redactor.redact(message)
        self.assertNotIn(DB_PASSWORD, out)
        self.assertNotIn("backup-secret-value", out)
        self.assertIn("***", out)

    def test_ignores_empty_secrets(self):
        redactor = SecretRedactor(["", None, "abc"])
        self.assertEqual(redactor.redact("abc and nadir"), "*** and nadir")

    def test_redacts_longest_first(self):
        redactor = SecretRedactor(["secret", "secret-longer"])
        self.assertEqual(redactor.redact("secret-longer"), "***")


class Sha256Tests(unittest.TestCase):
    def test_sha256_file_matches_hashlib(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.bin"
            path.write_bytes(b"hello world")
            self.assertEqual(backup_db.sha256_file(path), hashlib.sha256(b"hello world").hexdigest())


class ObjectKeyTests(unittest.TestCase):
    def test_key_format_and_prefix_normalization(self):
        when = datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(
            backup_db.backup_object_key("postgres", when),
            "postgres/tourpie-20261206T020000Z.pgcustom.age",
        )
        self.assertEqual(
            backup_db.backup_object_key("postgres/", when),
            "postgres/tourpie-20261206T020000Z.pgcustom.age",
        )


class RetentionTests(unittest.TestCase):
    def _backups(self, count, *, start=None):
        base = start or datetime(2026, 1, 1, 2, 0, tzinfo=timezone.utc)
        return [
            StoredBackup(key=f"k{index:02d}", last_modified=base + timedelta(days=index))
            for index in range(count)
        ]

    def test_daily_clamped_to_at_least_one(self):
        backups = self._backups(5)
        keep = backup_db.select_keys_to_keep(backups, daily=0, weekly=0, monthly=0)
        self.assertEqual(keep, {"k04"})  # newest only; never selects everything

    def test_daily_keeps_newest_n(self):
        backups = self._backups(10)
        keep = backup_db.select_keys_to_keep(backups, daily=3, weekly=0, monthly=0)
        self.assertEqual(keep, {"k09", "k08", "k07"})

    def test_weekly_extends_beyond_daily(self):
        # 21 consecutive days from 2026-01-01 (a Thursday) -> ISO weeks W01..W04.
        # daily=2 keeps the newest two; weekly=3 keeps the newest artifact of each of
        # the last three distinct weeks, so the union reaches further than daily alone.
        backups = self._backups(21)
        keep = backup_db.select_keys_to_keep(backups, daily=2, weekly=3, monthly=0)
        self.assertEqual(keep, {"k20", "k19", "k17", "k10"})
        self.assertNotIn("k00", keep)

    def test_newest_artifact_is_always_kept(self):
        backups = self._backups(10)
        keep = backup_db.select_keys_to_keep(backups, daily=0, weekly=1, monthly=1)
        self.assertIn("k09", keep)


class RunBackupTests(unittest.TestCase):
    def test_happy_path_uploads_verifies_and_returns_result(self):
        runner = FakeRunner()
        client = FakeS3()
        config = make_config()
        with self.assertLogs("tourpie.backup", level="INFO") as logs:
            result = backup_db.run_backup(config, runner=runner, s3_client=client)

        self.assertTrue(result.key.startswith("postgres/tourpie-"))
        self.assertTrue(result.key.endswith(".pgcustom.age"))
        self.assertEqual(result.size, len(DUMP_BYTES))
        self.assertEqual(result.sha256, hashlib.sha256(DUMP_BYTES).hexdigest())
        self.assertIn(result.key, client.uploaded)
        # The backup is considered successful only after verification.
        self.assertIn("Backup verified", "\n".join(logs.output))
        # No pre-existing artifacts -> nothing pruned.
        self.assertEqual(client.deleted_objects, [])

    def test_runner_receives_env_as_keyword(self):
        # Regression: ``_run_command`` must call the runner as ``runner(args, env=env)``.
        # A positional call works for fakes that accept ``env`` positionally but breaks
        # the real ``subprocess.run`` (its 2nd positional parameter is ``bufsize``).
        runner = KeywordOnlyEnvRunner()
        client = FakeS3()
        result = backup_db.run_backup(make_config(), runner=runner, s3_client=client)

        self.assertIn(result.key, client.uploaded)
        # pg_dump + age were both invoked. pg_dump gets the credentials via PG*, while
        # age runs with a minimal environment that never sees the database password.
        self.assertEqual(len(runner.commands), 2)
        self.assertIn("PGPASSWORD", runner.envs[0])
        self.assertNotIn(DB_PASSWORD, runner.envs[1].values())

    def test_logs_never_contain_secrets(self):
        runner = FakeRunner()
        client = FakeS3()
        config = make_config()
        with self.assertLogs("tourpie.backup", level="DEBUG") as logs:
            backup_db.run_backup(config, runner=runner, s3_client=client)
        joined = "\n".join(logs.output)
        self.assertNotIn(DB_PASSWORD, joined)
        self.assertNotIn("backup-secret-value", joined)

    def test_verification_failure_raises_and_does_not_prune(self):
        runner = FakeRunner()
        client = FakeS3()
        config = make_config()
        # Seed an old artifact that must survive a failed run.
        client.list_page = [
            {"Key": "postgres/tourpie-20260101T000000Z.pgcustom.age",
             "LastModified": datetime(2026, 1, 1, tzinfo=timezone.utc), "Size": 10}
        ]
        original_head = client.head_object

        def broken_head(Bucket, Key, **kwargs):
            head = original_head(Bucket, Key, **kwargs)
            head["ContentLength"] = head["ContentLength"] + 1  # simulate size mismatch
            return head

        client.head_object = broken_head
        with self.assertRaises(VerificationError):
            backup_db.run_backup(config, runner=runner, s3_client=client)

        # The bad object is best-effort removed, but retention never ran.
        self.assertTrue(client.deleted_single)
        self.assertEqual(client.deleted_objects, [])

    def test_native_checksum_short_circuits_download(self):
        client = FakeS3()
        result = backup_db.run_backup(make_config(), runner=FakeRunner(), s3_client=client)

        self.assertIn(result.key, client.uploaded)
        # A matching server-computed checksum verifies without downloading the object.
        self.assertEqual(client.get_calls, [])

    def test_corrupted_remote_content_is_detected(self):
        client = FakeS3()
        client.corrupt_upload = True  # same size, different bytes
        with self.assertRaises(VerificationError):
            backup_db.run_backup(make_config(), runner=FakeRunner(), s3_client=client)
        # The unverifiable object is removed so it can never be treated as a backup.
        self.assertTrue(client.deleted_single)

    def test_corrupted_content_without_native_checksum_falls_back_to_download(self):
        client = FakeS3()
        client.supports_checksum = False
        client.corrupt_upload = True
        with self.assertRaises(VerificationError):
            backup_db.run_backup(make_config(), runner=FakeRunner(), s3_client=client)
        # Verification downloaded and hashed the stored bytes.
        self.assertTrue(client.get_calls)
        self.assertTrue(client.deleted_single)

    def test_no_prune_when_content_corrupted(self):
        client = FakeS3()
        client.corrupt_upload = True
        client.list_page = [
            {"Key": "postgres/tourpie-20260101T000000Z.pgcustom.age",
             "LastModified": datetime(2026, 1, 1, tzinfo=timezone.utc), "Size": 10}
        ]
        with self.assertRaises(VerificationError):
            backup_db.run_backup(make_config(), runner=FakeRunner(), s3_client=client)
        # Retention must never run before integrity verification succeeds.
        self.assertEqual(client.deleted_objects, [])

    def test_retention_prunes_only_after_verified_upload(self):
        runner = FakeRunner()
        client = FakeS3()
        config = make_config(retention_daily=1, retention_weekly=0, retention_monthly=0)
        fixed_when = datetime(2026, 2, 1, tzinfo=timezone.utc)
        fresh_key = backup_db.backup_object_key(config.s3_prefix, fixed_when)
        # The freshly uploaded artifact is present in the bucket listing and is the
        # newest, so it must be retained while the older artifacts are pruned.
        client.list_page.append(
            {"Key": fresh_key, "LastModified": fixed_when, "Size": 10}
        )
        old_keys = []
        for index in range(5):
            key = f"postgres/tourpie-2026010{index + 1}T000000Z.pgcustom.age"
            old_keys.append(key)
            client.list_page.append(
                {"Key": key,
                 "LastModified": datetime(2026, 1, index + 1, tzinfo=timezone.utc), "Size": 10}
            )
        result = backup_db.run_backup(config, runner=runner, s3_client=client, clock=lambda: fixed_when)

        self.assertEqual(result.key, fresh_key)
        # The freshly uploaded key is the newest -> kept; the older ones are pruned.
        self.assertNotIn(result.key, client.deleted_objects)
        self.assertEqual(set(client.deleted_objects), set(old_keys))

    def test_pg_dump_failure_is_redacted(self):
        runner = FakeRunner(
            fail_on={"pg_dump"}, stderr=f"pg_dump: could not connect (password={DB_PASSWORD})"
        )
        client = FakeS3()
        config = make_config()
        with self.assertRaises(CommandError) as ctx:
            backup_db.run_backup(config, runner=runner, s3_client=client)
        self.assertNotIn(DB_PASSWORD, str(ctx.exception))
        self.assertIn("***", str(ctx.exception))
        # Nothing was uploaded.
        self.assertEqual(client.uploaded, {})


class ConfigTests(unittest.TestCase):
    def test_from_env_requires_backup_values(self):
        with self.assertRaises(ConfigError) as ctx:
            BackupConfig.from_env({"DATABASE_URL": DATABASE_URL})
        message = str(ctx.exception)
        for name in ("BACKUP_S3_ENDPOINT_URL", "BACKUP_S3_BUCKET", "BACKUP_AGE_RECIPIENT"):
            self.assertIn(name, message)

    def test_from_env_populates_values_and_defaults(self):
        env = {
            "DATABASE_URL": DATABASE_URL,
            "BACKUP_S3_ENDPOINT_URL": "https://acct.r2.cloudflarestorage.com",
            "BACKUP_S3_BUCKET": "tourpie-backups",
            "BACKUP_S3_ACCESS_KEY_ID": "key",
            "BACKUP_S3_SECRET_ACCESS_KEY": "secret",
            "BACKUP_AGE_RECIPIENT": "age1qexample",
            "BACKUP_RETENTION_DAILY": "14",
        }
        config = BackupConfig.from_env(env)
        self.assertEqual(config.s3_bucket, "tourpie-backups")
        self.assertEqual(config.s3_prefix, "postgres/")
        self.assertEqual(config.retention_daily, 14)
        self.assertEqual(config.retention_weekly, 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
