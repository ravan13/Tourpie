"""PostgreSQL restore tool for TourPie (Task 37).

Restores an encrypted, offsite backup produced by ``scripts/backup_db.py`` into a
**fresh, explicitly supplied, non-production** database. It deliberately refuses the
common foot-guns of restore tooling:

* it refuses to run when the ambient environment is production
  (``TOURPIE_ENV`` / ``ENVIRONMENT`` / ``ENV`` = prod/production);
* it requires an explicit ``--target-url`` and will not fall back to the application
  database URL;
* it refuses a target that resolves to the *same* database (host + name) as the source;
* it refuses a target whose database name matches the source database or a
  production-looking name, and requires ``--confirm <dbname>`` to prove intent;
* restore credentials travel only through ``PG*`` environment variables, never argv,
  and all log/exception text is scrubbed by :class:`SecretRedactor`.

Every artifact is size- and checksum-verified after download and before the decrypted
dump is fed to ``pg_restore``.

Usage:
    backend/.venv/Scripts/python.exe scripts/restore_db.py \
        --target-url postgresql://user:pass@localhost:5432/tourpie_restore_test \
        --backup-key postgres/tourpie-20261206T020000Z.pgcustom.age \
        --age-identity /secure/age-identity.txt \
        --confirm tourpie_restore_test
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _SCRIPTS_DIR.parent
for _path in (_SCRIPTS_DIR, _BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from backup_db import (  # noqa: E402  (same-directory sibling module)
    DEFAULT_AGE_BINARY,
    DEFAULT_S3_REGION,
    BackupError,
    CommandError,
    CommandRunner,
    ConfigError,
    RestoreError,
    SecretRedactor,
    VerificationError,
    build_s3_client,
    _run_command,
    libpq_environment,
    minimal_child_environment,
    parse_postgres_url,
    sha256_file,
)

logger = logging.getLogger("tourpie.restore")

ENV_AGE_IDENTITY = "BACKUP_AGE_IDENTITY"
ENV_PG_RESTORE = "BACKUP_PG_RESTORE"
ENV_PSQL = "BACKUP_PSQL"

DEFAULT_PG_RESTORE = "pg_restore"
DEFAULT_PSQL = "psql"

# Counts user-visible relations in the target. A freshly created database reports 0;
# anything else means application objects already exist and the restore must abort.
_EMPTINESS_QUERY = (
    "SELECT count(*) FROM information_schema.tables "
    "WHERE table_schema NOT IN ('pg_catalog', 'information_schema');"
)

# A target database whose name matches one of these is refused outright.
_FORBIDDEN_DATABASE_NAMES = {"prod", "production", "live"}

# Environment variable names that select the runtime environment.
_ENVIRONMENT_NAMES = ("TOURPIE_ENV", "ENVIRONMENT", "ENV")
_PRODUCTION_NAMES = {"prod", "production"}


class RestoreSafetyError(RestoreError):
    """Raised when a restore target or environment is unsafe."""


def environment_name(env: Optional[Dict[str, str]] = None) -> str:
    env = os.environ if env is None else env
    for name in _ENVIRONMENT_NAMES:
        value = (env.get(name) or "").strip().lower()
        if value:
            return value
    return "development"


def is_production_environment(env: Optional[Dict[str, str]] = None) -> bool:
    return environment_name(env) in _PRODUCTION_NAMES


@dataclass(frozen=True)
class RestoreConfig:
    target_url: str
    source_url: str
    backup_key: str
    age_identity: str
    confirm: str
    environment: str = "development"
    s3_endpoint_url: str = ""
    s3_bucket: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_region: str = DEFAULT_S3_REGION
    pg_restore_path: str = DEFAULT_PG_RESTORE
    psql_path: str = DEFAULT_PSQL
    age_path: str = DEFAULT_AGE_BINARY
    tmp_dir: Optional[str] = None

    @property
    def secrets(self) -> List[str]:
        secrets: List[str] = [self.s3_secret_access_key, self.s3_access_key_id]
        for url in (self.target_url, self.source_url):
            try:
                secrets.append(parse_postgres_url(url).password)
            except ConfigError:
                secrets.append("")
        secrets.extend([self.target_url, self.source_url])
        return secrets


def validate_restore_target(config: RestoreConfig, *, env: Optional[Dict[str, str]] = None) -> None:
    """Reject production environments and unsafe restore targets. Raises on any risk."""
    if is_production_environment(env):
        raise RestoreSafetyError(
            "Refusing to restore: the current environment is production. "
            "Restores are only permitted against a non-production target."
        )
    if not (config.target_url or "").strip():
        raise RestoreSafetyError("Refusing to restore: --target-url is required and explicit.")
    if not (config.backup_key or "").strip():
        raise RestoreSafetyError("Refusing to restore: --backup-key is required.")
    if not (config.age_identity or "").strip():
        raise RestoreSafetyError("Refusing to restore: --age-identity is required.")

    target = parse_postgres_url(config.target_url)
    if not target.database or target.database.lower() in _FORBIDDEN_DATABASE_NAMES:
        raise RestoreSafetyError(
            f"Refusing to restore into database {target.database!r}; "
            "choose a fresh, non-production database name."
        )

    if config.source_url:
        try:
            source = parse_postgres_url(config.source_url)
        except ConfigError:
            source = None
        if source is not None:
            if target.identity() == source.identity():
                raise RestoreSafetyError(
                    "Refusing to restore: the target resolves to the same database "
                    "as the source (same host and database name)."
                )
            if target.database.lower() == source.database.lower():
                raise RestoreSafetyError(
                    "Refusing to restore: the target database name matches the source "
                    "database; supply a distinct, fresh database."
                )

    if (config.confirm or "").strip() != target.database:
        raise RestoreSafetyError(
            "Refusing to restore: --confirm must exactly match the target database name "
            f"{target.database!r}."
        )


# --------------------------------------------------------------------------- #
# Target emptiness check
# --------------------------------------------------------------------------- #
# A callable that runs a query command and returns an object with returncode/stdout/
# stderr. Injected so the probe can be tested without a real psql or database.
QueryRunner = Callable[[List[str], Dict[str, str]], object]


def default_query_runner(command, env):
    """Run a query with stdout captured (used only for the emptiness probe)."""
    return subprocess.run(list(command), env=dict(env), capture_output=True, text=True)


def count_target_objects(
    config: RestoreConfig, *, query_runner: QueryRunner, redactor: SecretRedactor
) -> int:
    """Return the number of non-system relations already present in the target.

    Credentials reach ``psql`` only through ``PG*`` environment variables, never argv.
    """
    env = minimal_child_environment()
    env.update(libpq_environment(config.target_url))
    command = [config.psql_path, "-X", "-q", "-A", "-t", "-c", _EMPTINESS_QUERY]
    proc = query_runner(list(command), env)
    if getattr(proc, "returncode", 0):
        raise CommandError(
            "Could not inspect the target database: {}".format(
                redactor.redact(getattr(proc, "stderr", "") or "")
            )
        )
    stdout = (getattr(proc, "stdout", "") or "").strip()
    first_line = stdout.splitlines()[0].strip() if stdout else ""
    try:
        return int(first_line)
    except ValueError as exc:
        raise RestoreSafetyError(
            "Could not determine whether the target database is empty "
            "(unexpected inspection output: {}).".format(redactor.redact(stdout))
        ) from exc


def assert_target_is_empty(
    config: RestoreConfig, *, query_runner: QueryRunner, redactor: SecretRedactor
) -> None:
    """Abort unless the explicitly supplied target is a fresh, empty database.

    Restoring into a database that already holds application objects or data can merge
    an old schema with a new dump and silently corrupt the result, so the target must be
    empty before ``pg_restore`` is allowed to run.
    """
    count = count_target_objects(config, query_runner=query_runner, redactor=redactor)
    if count > 0:
        raise RestoreSafetyError(
            "Refusing to restore: the target database {!r} is not empty "
            "({} application object(s) already present). Supply a fresh, explicitly "
            "created database.".format(parse_postgres_url(config.target_url).database, count)
        )


# --------------------------------------------------------------------------- #
# Pipeline steps
# --------------------------------------------------------------------------- #
def download_backup(client, *, bucket: str, key: str, destination: Path) -> None:
    """Stream the encrypted artifact from the backup bucket to ``destination``."""
    response = client.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    with open(destination, "wb") as handle:
        while True:
            chunk = body.read(1024 * 1024)
            if not chunk:
                break
            handle.write(chunk)


def verify_downloaded_backup(client, *, bucket: str, key: str, path: Path) -> str:
    """Verify the downloaded artifact's size and SHA-256 against the stored metadata."""
    head = client.head_object(Bucket=bucket, Key=key)
    metadata = {str(k).lower(): str(v) for k, v in (head.get("Metadata") or {}).items()}
    stored_sha256 = metadata.get("sha256", "")
    size = path.stat().st_size
    actual_sha256 = sha256_file(path)
    if int(head.get("ContentLength", -1)) != size or stored_sha256 != actual_sha256:
        raise VerificationError(
            "Downloaded backup failed verification (size={} expected={}, sha256 match={}).".format(
                size, head.get("ContentLength"), stored_sha256 == actual_sha256
            )
        )
    return actual_sha256


def decrypt_dump(
    config: RestoreConfig,
    source: Path,
    destination: Path,
    *,
    runner: CommandRunner,
    redactor: SecretRedactor,
) -> None:
    """Decrypt ``source`` with the ``age`` identity into ``destination``."""
    env = minimal_child_environment()
    command = [
        config.age_path,
        "--decrypt",
        "--identity",
        config.age_identity,
        "--output",
        str(destination),
        str(source),
    ]
    _run_command(runner, command, env, redactor)


def restore_database(
    config: RestoreConfig,
    dump_path: Path,
    *,
    runner: CommandRunner,
    redactor: SecretRedactor,
) -> None:
    """Run ``pg_restore`` into the target with credentials supplied via PG* env vars."""
    env = minimal_child_environment()
    env.update(libpq_environment(config.target_url))
    command = [
        config.pg_restore_path,
        "--clean",
        "--if-exists",
        "--no-owner",
        "--no-privileges",
        str(dump_path),
    ]
    _run_command(runner, command, env, redactor)


@dataclass
class RestoreResult:
    target_database: str
    backup_key: str
    size: int = 0
    sha256: str = ""
    steps: List[str] = field(default_factory=list)


def run_restore(
    config: RestoreConfig,
    *,
    runner: CommandRunner,
    s3_client=None,
    env: Optional[Dict[str, str]] = None,
    query_runner: Optional[QueryRunner] = None,
) -> RestoreResult:
    """Run the full restore pipeline into the validated non-production target."""
    env = os.environ if env is None else env
    validate_restore_target(config, env=env)

    redactor = SecretRedactor(config.secrets)
    query_runner = query_runner or default_query_runner

    # The target must be empty *before* anything is downloaded or restored into it, so a
    # non-empty target aborts without touching S3 or the destination database.
    assert_target_is_empty(config, query_runner=query_runner, redactor=redactor)

    client = s3_client if s3_client is not None else build_s3_client(config)
    target = parse_postgres_url(config.target_url)

    with tempfile.TemporaryDirectory(dir=config.tmp_dir) as tmp_dir:
        tmp = Path(tmp_dir)
        encrypted_path = tmp / "restore.pgcustom.age"
        plain_path = tmp / "restore.pgcustom"

        logger.info("Downloading backup %s.", config.backup_key)
        download_backup(client, bucket=config.s3_bucket, key=config.backup_key, destination=encrypted_path)
        sha256 = verify_downloaded_backup(
            client, bucket=config.s3_bucket, key=config.backup_key, path=encrypted_path
        )
        size = encrypted_path.stat().st_size

        logger.info("Decrypting backup.")
        decrypt_dump(config, encrypted_path, plain_path, runner=runner, redactor=redactor)

        logger.info("Restoring into database %s.", target.database)
        restore_database(config, plain_path, runner=runner, redactor=redactor)

    return RestoreResult(
        target_database=target.database,
        backup_key=config.backup_key,
        size=size,
        sha256=sha256,
        steps=["download", "verify", "decrypt", "pg_restore"],
    )


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Restore a TourPie PostgreSQL backup.")
    parser.add_argument("--target-url", required=True, help="explicit restore target (non-production)")
    parser.add_argument("--backup-key", required=True, help="object key of the backup to restore")
    parser.add_argument("--age-identity", required=True, help="path to the age private key")
    parser.add_argument("--confirm", required=True, help="must equal the target database name")
    parser.add_argument("--verbose", action="store_true", help="enable debug logging")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    from backup_db import ENV_S3_ACCESS_KEY_ID, ENV_S3_BUCKET, ENV_S3_ENDPOINT_URL, ENV_S3_REGION, ENV_S3_SECRET_ACCESS_KEY
    from backup_db import _default_database_url

    env = dict(os.environ)
    config = RestoreConfig(
        target_url=args.target_url,
        source_url=env.get("DATABASE_URL") or _default_database_url(),
        backup_key=args.backup_key,
        age_identity=args.age_identity,
        confirm=args.confirm,
        environment=environment_name(env),
        s3_endpoint_url=(env.get(ENV_S3_ENDPOINT_URL) or "").strip(),
        s3_bucket=(env.get(ENV_S3_BUCKET) or "").strip(),
        s3_access_key_id=(env.get(ENV_S3_ACCESS_KEY_ID) or "").strip(),
        s3_secret_access_key=(env.get(ENV_S3_SECRET_ACCESS_KEY) or "").strip(),
        s3_region=(env.get(ENV_S3_REGION) or DEFAULT_S3_REGION).strip(),
        pg_restore_path=(env.get(ENV_PG_RESTORE) or DEFAULT_PG_RESTORE).strip(),
        psql_path=(env.get(ENV_PSQL) or DEFAULT_PSQL).strip(),
        age_path=(env.get("BACKUP_AGE_BINARY") or DEFAULT_AGE_BINARY).strip(),
    )
    redactor = SecretRedactor(config.secrets)
    try:
        result = run_restore(config, runner=subprocess.run, env=env)
    except BackupError as exc:
        logger.error("Restore refused/failed: %s", redactor.redact(exc))
        return 1
    except Exception as exc:  # pragma: no cover - unexpected
        logger.error("Restore failed: %s", redactor.redact(exc))
        return 1
    logger.info("Restore complete into %s (backup=%s).", result.target_database, result.backup_key)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
