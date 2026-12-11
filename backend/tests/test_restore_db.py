"""Tests for scripts/restore_db.py (Task 37 - Step 2).

Hermetic: ``psql``/``age``/``pg_restore`` are simulated by fake runners and the S3
client is a fake - no network, no real tools, and no production or staging database is
ever contacted. No real restore is performed.

Covers the restore safety guards (production environment, forbidden/unsafe targets,
``--confirm`` proof, empty-target requirement), the download -> verify -> decrypt ->
pg_restore happy path, checksum verification, failure handling and secret redaction.

Run with:
    backend/.venv/Scripts/python.exe tests/test_restore_db.py
"""

import hashlib
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import backup_db  # noqa: E402
import restore_db  # noqa: E402
from backup_db import CommandError, SecretRedactor, VerificationError  # noqa: E402
from restore_db import RestoreConfig, RestoreSafetyError  # noqa: E402

DB_PASSWORD = "sup3rsecret"
DATABASE_URL = f"postgresql+psycopg2://tourpie_user:{DB_PASSWORD}@db.internal:5432/tourpie"
RESTORE_PASSWORD = "restore-secret-pw"
TARGET_DB = "tourpie_restore_test"
TARGET_URL = f"postgresql://restore_user:{RESTORE_PASSWORD}@localhost:5432/{TARGET_DB}"
BACKUP_KEY = "postgres/tourpie-20261206T020000Z.pgcustom.age"
AGE_IDENTITY = "/secure/age-identity.txt"
DUMP_BYTES = b"PGDUMP-CUSTOM-FORMAT-BYTES"
S3_SECRET = "backup-secret-value"


class FakeRunner:
    """Simulate age/pg_restore: record the command + env and materialise output files."""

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

    def programs(self):
        return [Path(command[0]).name for command in self.commands]

    def all_arguments(self):
        return [argument for command in self.commands for argument in command]


class FakeQueryRunner:
    """Simulate the ``psql`` emptiness probe with canned stdout/returncode/stderr."""

    def __init__(self, *, stdout="0", returncode=0, stderr=""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr
        self.commands = []
        self.envs = []

    def __call__(self, command, env):
        self.commands.append(list(command))
        self.envs.append(dict(env))
        return types.SimpleNamespace(
            returncode=self.returncode, stdout=self.stdout, stderr=self.stderr
        )


class FakeS3:
    """Minimal in-memory S3-compatible client for the restore path."""

    def __init__(self):
        self.store = {}
        self.metadata = {}
        self.get_calls = []
        self.head_calls = []
        self.head_override = {}

    def put(self, key, data, metadata=None):
        self.store[key] = data
        self.metadata[key] = metadata or {"sha256": hashlib.sha256(data).hexdigest()}
        return self

    def get_object(self, Bucket, Key):
        self.get_calls.append((Bucket, Key))
        return {"Body": io.BytesIO(self.store[Key])}

    def head_object(self, Bucket, Key):
        self.head_calls.append((Bucket, Key))
        if Key in self.head_override:
            return self.head_override[Key]
        return {"ContentLength": len(self.store[Key]), "Metadata": self.metadata[Key]}


def empty_target():
    """A query runner that reports an empty target database."""
    return FakeQueryRunner(stdout="0")


def make_config(**overrides):
    values = dict(
        target_url=TARGET_URL,
        source_url=DATABASE_URL,
        backup_key=BACKUP_KEY,
        age_identity=AGE_IDENTITY,
        confirm=TARGET_DB,
        environment="development",
        s3_endpoint_url="https://acct.r2.cloudflarestorage.com",
        s3_bucket="tourpie-backups",
        s3_access_key_id="BACKUPACCESSKEY",
        s3_secret_access_key=S3_SECRET,
        s3_region="auto",
        pg_restore_path="pg_restore",
        psql_path="psql",
        age_path="age",
        tmp_dir=None,
    )
    values.update(overrides)
    return RestoreConfig(**values)


class EnvironmentTests(unittest.TestCase):
    def test_environment_defaults_to_development(self):
        self.assertEqual(restore_db.environment_name({}), "development")
        self.assertFalse(restore_db.is_production_environment({}))

    def test_production_names_detected_case_insensitively(self):
        self.assertTrue(restore_db.is_production_environment({"ENVIRONMENT": "PROD"}))
        self.assertTrue(restore_db.is_production_environment({"ENV": " production "}))
        self.assertFalse(restore_db.is_production_environment({"ENVIRONMENT": "staging"}))
        self.assertFalse(restore_db.is_production_environment({"ENVIRONMENT": "development"}))

    def test_environment_name_precedence(self):
        env = {"TOURPIE_ENV": "development", "ENVIRONMENT": "prod", "ENV": "prod"}
        self.assertEqual(restore_db.environment_name(env), "development")


class ValidateRestoreTargetTests(unittest.TestCase):
    def test_accepts_a_safe_fresh_target(self):
        # No exception means the target is acceptable.
        restore_db.validate_restore_target(make_config(), env={})

    def test_rejects_production_environment(self):
        with self.assertRaises(RestoreSafetyError):
            restore_db.validate_restore_target(make_config(), env={"TOURPIE_ENV": "production"})

    def test_requires_explicit_target_url(self):
        with self.assertRaises(RestoreSafetyError):
            restore_db.validate_restore_target(make_config(target_url=""), env={})

    def test_requires_backup_key(self):
        with self.assertRaises(RestoreSafetyError):
            restore_db.validate_restore_target(make_config(backup_key=""), env={})

    def test_requires_age_identity(self):
        with self.assertRaises(RestoreSafetyError):
            restore_db.validate_restore_target(make_config(age_identity=""), env={})

    def test_rejects_production_looking_database_name(self):
        with self.assertRaises(RestoreSafetyError):
            restore_db.validate_restore_target(
                make_config(
                    target_url="postgresql://u:p@localhost:5432/production",
                    confirm="production",
                ),
                env={},
            )

    def test_rejects_target_that_is_the_source_database(self):
        # Same host and database name as the source.
        with self.assertRaises(RestoreSafetyError):
            restore_db.validate_restore_target(
                make_config(
                    target_url="postgresql://other:pw@db.internal:5432/tourpie",
                    confirm="tourpie",
                ),
                env={},
            )

    def test_rejects_target_database_name_matching_source(self):
        # Different host, but the database name equals the source database.
        with self.assertRaises(RestoreSafetyError):
            restore_db.validate_restore_target(
                make_config(
                    target_url="postgresql://u:p@localhost:5432/tourpie",
                    confirm="tourpie",
                ),
                env={},
            )

    def test_rejects_confirm_mismatch(self):
        with self.assertRaises(RestoreSafetyError):
            restore_db.validate_restore_target(make_config(confirm="something_else"), env={})


class TargetEmptinessTests(unittest.TestCase):
    def test_empty_target_is_accepted(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        runner = FakeRunner()
        # psql -A -t may pad with whitespace/newlines; parsing must tolerate it.
        query = FakeQueryRunner(stdout="\n0\n")
        result = restore_db.run_restore(
            make_config(), runner=runner, s3_client=client, env={}, query_runner=query
        )
        self.assertEqual(result.target_database, TARGET_DB)
        self.assertEqual(runner.programs(), ["age", "pg_restore"])

    def test_non_empty_target_is_rejected_before_download(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        runner = FakeRunner()
        query = FakeQueryRunner(stdout="7")
        with self.assertRaises(RestoreSafetyError) as ctx:
            restore_db.run_restore(
                make_config(), runner=runner, s3_client=client, env={}, query_runner=query
            )
        self.assertIn(TARGET_DB, str(ctx.exception))
        # Aborted before touching S3 or the destination database.
        self.assertEqual(client.get_calls, [])
        self.assertEqual(runner.commands, [])

    def test_count_target_objects_parses_output(self):
        redactor = SecretRedactor(make_config().secrets)
        query = FakeQueryRunner(stdout="3\n")
        count = restore_db.count_target_objects(
            make_config(), query_runner=query, redactor=redactor
        )
        self.assertEqual(count, 3)

    def test_inspection_failure_is_redacted(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        query = FakeQueryRunner(returncode=1, stderr=f"psql: could not connect password={RESTORE_PASSWORD}")
        with self.assertRaises(CommandError) as ctx:
            restore_db.run_restore(
                make_config(), runner=FakeRunner(), s3_client=client, env={}, query_runner=query
            )
        message = str(ctx.exception)
        self.assertNotIn(RESTORE_PASSWORD, message)
        self.assertIn("***", message)

    def test_unexpected_inspection_output_is_rejected(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        query = FakeQueryRunner(stdout="not-a-number")
        with self.assertRaises(RestoreSafetyError):
            restore_db.run_restore(
                make_config(), runner=FakeRunner(), s3_client=client, env={}, query_runner=query
            )

    def test_probe_uses_pg_env_and_never_argv_for_credentials(self):
        redactor = SecretRedactor(make_config().secrets)
        query = FakeQueryRunner(stdout="0")
        restore_db.count_target_objects(make_config(), query_runner=query, redactor=redactor)

        joined = " ".join(query.commands[0])
        self.assertNotIn(RESTORE_PASSWORD, joined)
        self.assertNotIn("postgresql://", joined)
        # Credentials reached psql only through the environment.
        self.assertEqual(query.envs[0]["PGPASSWORD"], RESTORE_PASSWORD)
        self.assertEqual(query.envs[0]["PGDATABASE"], TARGET_DB)
        self.assertEqual(query.envs[0]["PGUSER"], "restore_user")


class DownloadAndVerifyTests(unittest.TestCase):
    def test_download_writes_exact_bytes(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "artifact.age"
            restore_db.download_backup(
                client, bucket="tourpie-backups", key=BACKUP_KEY, destination=destination
            )
            self.assertEqual(destination.read_bytes(), DUMP_BYTES)

    def test_verify_returns_sha256_when_size_and_checksum_match(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "artifact.age"
            path.write_bytes(DUMP_BYTES)
            digest = restore_db.verify_downloaded_backup(
                client, bucket="tourpie-backups", key=BACKUP_KEY, path=path
            )
        self.assertEqual(digest, hashlib.sha256(DUMP_BYTES).hexdigest())

    def test_verify_rejects_checksum_mismatch(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES, metadata={"sha256": "deadbeef"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "artifact.age"
            path.write_bytes(DUMP_BYTES)
            with self.assertRaises(VerificationError):
                restore_db.verify_downloaded_backup(
                    client, bucket="tourpie-backups", key=BACKUP_KEY, path=path
                )

    def test_verify_rejects_size_mismatch(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        client.head_override[BACKUP_KEY] = {
            "ContentLength": len(DUMP_BYTES) + 5,
            "Metadata": {"sha256": hashlib.sha256(DUMP_BYTES).hexdigest()},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "artifact.age"
            path.write_bytes(DUMP_BYTES)
            with self.assertRaises(VerificationError):
                restore_db.verify_downloaded_backup(
                    client, bucket="tourpie-backups", key=BACKUP_KEY, path=path
                )


class RunRestoreTests(unittest.TestCase):
    def test_happy_path_downloads_verifies_decrypts_and_restores(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        runner = FakeRunner()
        config = make_config()

        result = restore_db.run_restore(
            config, runner=runner, s3_client=client, env={}, query_runner=empty_target()
        )

        self.assertEqual(result.target_database, TARGET_DB)
        self.assertEqual(result.backup_key, BACKUP_KEY)
        self.assertEqual(result.size, len(DUMP_BYTES))
        self.assertEqual(result.sha256, hashlib.sha256(DUMP_BYTES).hexdigest())
        self.assertEqual(result.steps, ["download", "verify", "decrypt", "pg_restore"])
        # age decrypt then pg_restore, in that order.
        self.assertEqual(runner.programs(), ["age", "pg_restore"])
        restore_command = runner.commands[-1]
        self.assertIn("--clean", restore_command)
        self.assertIn("--if-exists", restore_command)
        self.assertIn("--no-owner", restore_command)
        self.assertIn("--no-privileges", restore_command)

    def test_logs_never_contain_secrets(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        runner = FakeRunner()
        with self.assertLogs("tourpie.restore", level="DEBUG") as logs:
            restore_db.run_restore(
                make_config(), runner=runner, s3_client=client, env={}, query_runner=empty_target()
            )
        joined = "\n".join(logs.output)
        self.assertNotIn(DB_PASSWORD, joined)
        self.assertNotIn(RESTORE_PASSWORD, joined)
        self.assertNotIn(S3_SECRET, joined)

    def test_verification_failure_aborts_before_decrypt_or_restore(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES, metadata={"sha256": "deadbeef"})
        runner = FakeRunner()
        with self.assertRaises(VerificationError):
            restore_db.run_restore(
                make_config(), runner=runner, s3_client=client, env={}, query_runner=empty_target()
            )
        # Nothing was decrypted or restored.
        self.assertEqual(runner.commands, [])

    def test_production_environment_blocks_restore_before_any_download(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        query = empty_target()
        with self.assertRaises(RestoreSafetyError):
            restore_db.run_restore(
                make_config(),
                runner=FakeRunner(),
                s3_client=client,
                env={"ENVIRONMENT": "prod"},
                query_runner=query,
            )
        self.assertEqual(client.get_calls, [])
        self.assertEqual(query.commands, [])

    def test_pg_restore_failure_is_redacted(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        runner = FakeRunner(
            fail_on={"pg_restore"},
            stderr=f"pg_restore: could not connect (password={RESTORE_PASSWORD})",
        )
        with self.assertRaises(CommandError) as ctx:
            restore_db.run_restore(
                make_config(), runner=runner, s3_client=client, env={}, query_runner=empty_target()
            )
        message = str(ctx.exception)
        self.assertNotIn(RESTORE_PASSWORD, message)
        self.assertIn("***", message)

    def test_commands_never_expose_credentials(self):
        client = FakeS3().put(BACKUP_KEY, DUMP_BYTES)
        runner = FakeRunner()
        restore_db.run_restore(
            make_config(), runner=runner, s3_client=client, env={}, query_runner=empty_target()
        )

        joined = " ".join(runner.all_arguments())
        self.assertNotIn(RESTORE_PASSWORD, joined)
        self.assertNotIn(DB_PASSWORD, joined)
        self.assertNotIn("postgresql://", joined)
        # Target credentials reached pg_restore only through the environment.
        pg_env = runner.envs[-1]
        self.assertEqual(pg_env["PGPASSWORD"], RESTORE_PASSWORD)
        self.assertEqual(pg_env["PGDATABASE"], TARGET_DB)
        self.assertEqual(pg_env["PGUSER"], "restore_user")


class RedactorIntegrationTests(unittest.TestCase):
    def test_config_secrets_include_urls_and_passwords(self):
        config = make_config()
        redactor = SecretRedactor(config.secrets)
        text = f"{TARGET_URL} {DATABASE_URL} {RESTORE_PASSWORD} {DB_PASSWORD} {S3_SECRET}"
        out = redactor.redact(text)
        for secret in (TARGET_URL, DATABASE_URL, RESTORE_PASSWORD, DB_PASSWORD, S3_SECRET):
            self.assertNotIn(secret, out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
