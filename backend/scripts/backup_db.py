"""PostgreSQL logical backup tool for TourPie (Task 37).

Provider-independent: it dumps any PostgreSQL database reachable through the same
``DATABASE_URL`` / ``DATABASE_*`` environment resolution the application already uses
(``app.database.build_postgres_url``), so no database behaviour is changed here.

Pipeline (see docs/BACKUP_RECOVERY.md for the runbook):

    1. ``pg_dump --format=custom`` straight to a private temporary file.
    2. Encrypt that dump with ``age`` *before* it ever leaves the host.
    3. Upload the encrypted artifact to a dedicated S3-compatible bucket using
       separate, least-privilege credentials.
    4. Verify the uploaded object's size and SHA-256 metadata.
    5. Prune old artifacts per the configured retention - only after verification.

Security rules enforced throughout:

* Credentials are passed to ``pg_dump`` through ``PG*`` environment variables, never
  as command-line arguments, so they cannot leak through the process list, and no
  command line is ever logged.
* Any text that reaches a log or an exception is passed through :class:`SecretRedactor`
  so the database password, the S3 secret and the access key id can never be printed.
* Retention never runs until the fresh backup has been uploaded *and* verified.

The module is import-safe: nothing runs on import and ``boto3`` is imported lazily, so
the pure helpers (URL parsing, retention selection, redaction) are unit-testable with no
AWS SDK installed.

Usage:
    backend/.venv/Scripts/python.exe scripts/backup_db.py
    backend/.venv/Scripts/python.exe scripts/backup_db.py --keep-daily 14 --dry-run
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence
from urllib.parse import parse_qs, unquote, urlsplit

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# Load the same .env files as app.database / app.services.storage so BACKUP_* values
# can live alongside the rest of the backend configuration. Never overrides OS env.
try:  # pragma: no cover - dotenv availability is environmental
    from dotenv import load_dotenv

    load_dotenv(_BACKEND_DIR / ".env", override=False)
    load_dotenv(_BACKEND_DIR.parent / ".env", override=False)
except Exception:  # pragma: no cover
    pass

logger = logging.getLogger("tourpie.backup")

# Environment variables carrying configuration. The database side intentionally reuses
# the application's own resolution; the backup side uses a *separate* namespace so the
# backup credentials are never the application's storage credentials.
ENV_S3_ENDPOINT_URL = "BACKUP_S3_ENDPOINT_URL"
ENV_S3_BUCKET = "BACKUP_S3_BUCKET"
ENV_S3_ACCESS_KEY_ID = "BACKUP_S3_ACCESS_KEY_ID"
ENV_S3_SECRET_ACCESS_KEY = "BACKUP_S3_SECRET_ACCESS_KEY"
ENV_S3_REGION = "BACKUP_S3_REGION"
ENV_S3_PREFIX = "BACKUP_S3_PREFIX"
ENV_RETENTION_DAILY = "BACKUP_RETENTION_DAILY"
ENV_RETENTION_WEEKLY = "BACKUP_RETENTION_WEEKLY"
ENV_RETENTION_MONTHLY = "BACKUP_RETENTION_MONTHLY"
ENV_AGE_RECIPIENT = "BACKUP_AGE_RECIPIENT"
ENV_TMP_DIR = "BACKUP_TMP_DIR"
ENV_PG_DUMP = "BACKUP_PG_DUMP"
ENV_AGE_BINARY = "BACKUP_AGE_BINARY"

DEFAULT_S3_REGION = "auto"
DEFAULT_S3_PREFIX = "postgres/"
DEFAULT_RETENTION_DAILY = 7
DEFAULT_RETENTION_WEEKLY = 4
DEFAULT_RETENTION_MONTHLY = 6
DEFAULT_PG_DUMP = "pg_dump"
DEFAULT_AGE_BINARY = "age"
BACKUP_SUFFIX = ".pgcustom.age"
_BACKUP_NAME_PREFIX = "tourpie-"
_TS_FORMAT = "%Y%m%dT%H%M%SZ"

# libpq environment variables: the only channel credentials travel through.
_LIBPQ_HOST = "PGHOST"
_LIBPQ_PORT = "PGPORT"
_LIBPQ_USER = "PGUSER"
_LIBPQ_PASSWORD = "PGPASSWORD"
_LIBPQ_DATABASE = "PGDATABASE"
_LIBPQ_SSLMODE = "PGSSLMODE"
_LIBPQ_SSLROOTCERT = "PGSSLROOTCERT"
_LIBPQ_CONNECT_TIMEOUT = "PGCONNECT_TIMEOUT"

# Query-string parameters we are willing to translate into libpq environment variables.
# Anything else is ignored (never silently forwarded).
_LIBPQ_PARAM_ENV = {
    "sslmode": _LIBPQ_SSLMODE,
    "sslrootcert": _LIBPQ_SSLROOTCERT,
    "connect_timeout": _LIBPQ_CONNECT_TIMEOUT,
}

# Non-secret variables carried into child processes so the tools run normally on both
# Windows and POSIX without inheriting any credential-bearing variable.
_SAFE_INHERITED_ENV = (
    "PATH",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "LANG",
    "LC_ALL",
    "HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
)


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class BackupError(Exception):
    """Base class for backup failures."""


class ConfigError(BackupError):
    """Raised when required configuration is missing or invalid."""


class CommandError(BackupError):
    """Raised when an external command (pg_dump / age) exits non-zero."""


class VerificationError(BackupError):
    """Raised when an uploaded object fails the size/checksum verification."""


class RestoreError(BackupError):
    """Raised for restore-side failures (shared base used by scripts/restore_db.py)."""


# --------------------------------------------------------------------------- #
# Secret handling
# --------------------------------------------------------------------------- #
class SecretRedactor:
    """Replace known secret values with ``***`` in any string bound for a log/exception.

    Only genuinely secret values should be registered (database password, S3 secret,
    access key id). Short/empty values are ignored so redaction never mangles ordinary
    text by accident.
    """

    MASK = "***"
    _MIN_LENGTH = 1

    def __init__(self, secrets: Sequence[Optional[str]]):
        unique = {
            str(secret)
            for secret in secrets
            if secret is not None and len(str(secret)) >= self._MIN_LENGTH
        }
        # Redact the longest secrets first so a secret that contains a shorter one is
        # fully replaced in a single pass.
        self._secrets = sorted(unique, key=len, reverse=True)

    def redact(self, text) -> str:
        if text is None:
            return ""
        out = str(text)
        for secret in self._secrets:
            out = out.replace(secret, self.MASK)
        return out

    def __call__(self, text) -> str:  # convenience so it can be passed as a filter
        return self.redact(text)


# --------------------------------------------------------------------------- #
# PostgreSQL URL parsing
# --------------------------------------------------------------------------- #
def normalize_postgres_url(url: str) -> str:
    """Strip a SQLAlchemy driver suffix (``postgresql+psycopg2`` -> ``postgresql``)."""
    scheme, separator, remainder = url.partition("://")
    if separator and "+" in scheme:
        scheme = scheme.split("+", 1)[0]
    return f"{scheme}://{remainder}" if separator else url


@dataclass(frozen=True)
class PostgresTarget:
    host: str
    port: str
    user: str
    password: str
    database: str
    params: Dict[str, str] = field(default_factory=dict)

    def identity(self) -> tuple:
        """A credential-free identity used to detect 'same database' restores."""
        return (self.host.lower(), self.port, self.database.lower())


def parse_postgres_url(url: str) -> PostgresTarget:
    """Parse a PostgreSQL URL into its components. Raises :class:`ConfigError` on misuse."""
    parts = urlsplit(url)
    scheme = parts.scheme.split("+", 1)[0].lower()
    if scheme not in ("postgres", "postgresql"):
        raise ConfigError("Only postgres:// or postgresql:// URLs are supported.")
    database = parts.path.lstrip("/")
    if not database:
        raise ConfigError("PostgreSQL URL must include a database name.")
    params = {key: values[0] for key, values in parse_qs(parts.query).items() if values}
    return PostgresTarget(
        host=parts.hostname or "",
        port=str(parts.port) if parts.port else "",
        user=unquote(parts.username) if parts.username else "",
        password=unquote(parts.password) if parts.password else "",
        database=unquote(database),
        params=params,
    )


def libpq_environment(url: str, *, connect_timeout: Optional[int] = None) -> Dict[str, str]:
    """Build a credential-safe ``PG*`` environment dict for pg_dump / pg_restore.

    Credentials live *only* here - never on a command line - so they cannot be read
    from the process list. A bounded ``connect_timeout`` is applied so an unreachable
    database fails fast rather than hanging.
    """
    target = parse_postgres_url(url)
    env: Dict[str, str] = {_LIBPQ_DATABASE: target.database}
    if target.host:
        env[_LIBPQ_HOST] = target.host
    if target.port:
        env[_LIBPQ_PORT] = target.port
    if target.user:
        env[_LIBPQ_USER] = target.user
    if target.password:
        env[_LIBPQ_PASSWORD] = target.password
    for param, value in target.params.items():
        env_name = _LIBPQ_PARAM_ENV.get(param.lower())
        if env_name:
            env[env_name] = value
    if connect_timeout is not None and _LIBPQ_CONNECT_TIMEOUT not in env:
        env[_LIBPQ_CONNECT_TIMEOUT] = str(int(connect_timeout))
    return env


def minimal_child_environment() -> Dict[str, str]:
    """A copy of the ambient environment containing no credential-bearing variables."""
    return {name: os.environ[name] for name in _SAFE_INHERITED_ENV if name in os.environ}


# --------------------------------------------------------------------------- #
# Small utilities
# --------------------------------------------------------------------------- #
def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def backup_object_key(prefix: str, when: datetime) -> str:
    """Build the object key for a backup taken at ``when`` (UTC, millisecond-free)."""
    normalized = prefix if prefix.endswith("/") or not prefix else prefix + "/"
    stamp = when.astimezone(timezone.utc).strftime(_TS_FORMAT)
    return f"{normalized}{_BACKUP_NAME_PREFIX}{stamp}{BACKUP_SUFFIX}"


def _run_command(
    runner: "CommandRunner",
    command: Sequence[str],
    env: Dict[str, str],
    redactor: SecretRedactor,
) -> None:
    """Run an external command, raising :class:`CommandError` (redacted) on failure.

    ``env`` is passed as a **keyword** argument because the production runner is
    :func:`subprocess.run`, whose second positional parameter is ``bufsize`` (not
    ``env``); passing it positionally raises ``TypeError: bufsize must be an integer``.
    """
    proc = runner(list(command), env=env)
    returncode = getattr(proc, "returncode", 0)
    if returncode:
        stderr = getattr(proc, "stderr", "") or ""
        raise CommandError(
            "Command {!r} failed with exit code {}: {}".format(
                command[0], returncode, redactor.redact(stderr)
            )
        )


# Type of the injected command runner: (command, env) -> object with returncode/stderr.
CommandRunner = Callable[[List[str], Dict[str, str]], object]


# --------------------------------------------------------------------------- #
# Retention (GFS: daily + weekly + monthly thinning)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class StoredBackup:
    key: str
    last_modified: datetime
    size: int = 0


def select_keys_to_keep(
    backups: Sequence[StoredBackup],
    *,
    daily: int,
    weekly: int,
    monthly: int,
) -> set:
    """Return the set of object keys to retain under a daily/weekly/monthly policy.

    A backup is kept when it is one of the newest ``daily`` artifacts, or the newest
    artifact of one of the last ``weekly`` ISO weeks, or the newest artifact of one of
    the last ``monthly`` calendar months. The union is retained; everything else is a
    prune candidate. ``daily`` is clamped to at least 1 so a misconfiguration can never
    select *every* artifact for deletion.
    """
    keep: set = set()
    ordered = sorted(backups, key=lambda b: (b.last_modified, b.key), reverse=True)

    daily = max(int(daily), 1)
    for backup in ordered[:daily]:
        keep.add(backup.key)

    if weekly > 0:
        weeks: List[tuple] = []
        for backup in ordered:
            year, week, _ = backup.last_modified.isocalendar()
            bucket = (year, week)
            if bucket not in weeks:
                weeks.append(bucket)
                keep.add(backup.key)
            if len(weeks) >= weekly:
                break

    if monthly > 0:
        months: List[tuple] = []
        for backup in ordered:
            bucket = (backup.last_modified.year, backup.last_modified.month)
            if bucket not in months:
                months.append(bucket)
                keep.add(backup.key)
            if len(months) >= monthly:
                break

    return keep


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def _read_int(env: Dict[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer.") from exc
    if value < 0:
        raise ConfigError(f"{name} must not be negative.")
    return value


def _default_database_url() -> str:
    """Resolve the application database URL lazily (keeps import side-effect free)."""
    from app.database import build_postgres_url

    return build_postgres_url()


@dataclass(frozen=True)
class BackupConfig:
    database_url: str
    s3_endpoint_url: str
    s3_bucket: str
    s3_access_key_id: str
    s3_secret_access_key: str
    age_recipient: str
    s3_region: str = DEFAULT_S3_REGION
    s3_prefix: str = DEFAULT_S3_PREFIX
    retention_daily: int = DEFAULT_RETENTION_DAILY
    retention_weekly: int = DEFAULT_RETENTION_WEEKLY
    retention_monthly: int = DEFAULT_RETENTION_MONTHLY
    pg_dump_path: str = DEFAULT_PG_DUMP
    age_path: str = DEFAULT_AGE_BINARY
    tmp_dir: Optional[str] = None

    @property
    def secrets(self) -> List[str]:
        password = ""
        try:
            password = parse_postgres_url(self.database_url).password
        except ConfigError:
            password = ""
        return [
            self.s3_secret_access_key,
            self.s3_access_key_id,
            password,
            self.database_url,
        ]

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "BackupConfig":
        env = dict(os.environ if env is None else env)
        required = {
            ENV_S3_ENDPOINT_URL: (env.get(ENV_S3_ENDPOINT_URL) or "").strip(),
            ENV_S3_BUCKET: (env.get(ENV_S3_BUCKET) or "").strip(),
            ENV_S3_ACCESS_KEY_ID: (env.get(ENV_S3_ACCESS_KEY_ID) or "").strip(),
            ENV_S3_SECRET_ACCESS_KEY: (env.get(ENV_S3_SECRET_ACCESS_KEY) or "").strip(),
            ENV_AGE_RECIPIENT: (env.get(ENV_AGE_RECIPIENT) or "").strip(),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ConfigError("Missing required backup configuration: " + ", ".join(missing))
        return cls(
            database_url=env.get("DATABASE_URL") or _default_database_url(),
            s3_endpoint_url=required[ENV_S3_ENDPOINT_URL],
            s3_bucket=required[ENV_S3_BUCKET],
            s3_access_key_id=required[ENV_S3_ACCESS_KEY_ID],
            s3_secret_access_key=required[ENV_S3_SECRET_ACCESS_KEY],
            age_recipient=required[ENV_AGE_RECIPIENT],
            s3_region=(env.get(ENV_S3_REGION) or DEFAULT_S3_REGION).strip(),
            s3_prefix=(env.get(ENV_S3_PREFIX) or DEFAULT_S3_PREFIX).strip(),
            retention_daily=_read_int(env, ENV_RETENTION_DAILY, DEFAULT_RETENTION_DAILY),
            retention_weekly=_read_int(env, ENV_RETENTION_WEEKLY, DEFAULT_RETENTION_WEEKLY),
            retention_monthly=_read_int(env, ENV_RETENTION_MONTHLY, DEFAULT_RETENTION_MONTHLY),
            pg_dump_path=(env.get(ENV_PG_DUMP) or DEFAULT_PG_DUMP).strip(),
            age_path=(env.get(ENV_AGE_BINARY) or DEFAULT_AGE_BINARY).strip(),
            tmp_dir=(env.get(ENV_TMP_DIR) or "").strip() or None,
        )


@dataclass
class BackupResult:
    key: str
    size: int
    sha256: str
    pruned: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# S3-compatible client (lazy boto3 import)
# --------------------------------------------------------------------------- #
def build_s3_client(config: BackupConfig):
    """Create a boto3 S3 client for the dedicated backup bucket.

    ``boto3`` is imported here (not at module load) so the script and its pure helpers
    can be imported and tested without the AWS SDK present.
    """
    import boto3  # local import: optional/heavy dependency

    return boto3.client(
        "s3",
        endpoint_url=config.s3_endpoint_url,
        aws_access_key_id=config.s3_access_key_id,
        aws_secret_access_key=config.s3_secret_access_key,
        region_name=config.s3_region,
    )


# --------------------------------------------------------------------------- #
# Pipeline steps
# --------------------------------------------------------------------------- #
def dump_database(
    config: BackupConfig,
    output_path: Path,
    *,
    runner: CommandRunner,
    redactor: SecretRedactor,
) -> None:
    """Run ``pg_dump --format=custom`` into ``output_path`` with credentials via env."""
    env = minimal_child_environment()
    env.update(libpq_environment(config.database_url))
    command = [
        config.pg_dump_path,
        "--format=custom",
        "--no-owner",
        "--no-privileges",
        "--file",
        str(output_path),
    ]
    _run_command(runner, command, env, redactor)


def encrypt_dump(
    config: BackupConfig,
    source: Path,
    destination: Path,
    *,
    runner: CommandRunner,
    redactor: SecretRedactor,
) -> None:
    """Encrypt ``source`` with ``age`` to the configured public recipient."""
    env = minimal_child_environment()
    command = [
        config.age_path,
        "--encrypt",
        "--recipient",
        config.age_recipient,
        "--output",
        str(destination),
        str(source),
    ]
    _run_command(runner, command, env, redactor)


def upload_backup(
    client,
    *,
    bucket: str,
    key: str,
    path: Path,
    sha256: str,
) -> None:
    """Upload the encrypted artifact and ask S3 to compute a whole-object SHA-256.

    ``ChecksumAlgorithm="SHA256"`` makes the service store a server-computed checksum
    that can be read back later, and the object metadata records the SHA-256 computed
    locally. *Neither* is trusted as proof of integrity on its own - see
    :func:`verify_uploaded_backup`, which hashes the actual stored bytes.
    """
    client.upload_file(
        Filename=str(path),
        Bucket=bucket,
        Key=key,
        ExtraArgs={
            "Metadata": {"sha256": sha256, "source": "tourpie-backup"},
            "ChecksumAlgorithm": "SHA256",
        },
    )


def _delete_object_best_effort(client, *, bucket: str, key: str) -> None:
    """Remove an object that failed verification, ignoring cleanup errors."""
    try:
        client.delete_object(Bucket=bucket, Key=key)
    except Exception:  # pragma: no cover - best effort cleanup
        pass


def _native_checksum_sha256(client, *, bucket: str, key: str) -> Optional[str]:
    """Return the service-computed SHA-256 (hex) for ``key``, or ``None`` if unavailable.

    This reads S3's *own* checksum (``ChecksumMode="ENABLED"``), not the object metadata
    the client wrote. Providers that do not implement checksums return nothing, and the
    caller falls back to hashing the stored bytes.
    """
    try:
        head = client.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
    except Exception:  # unsupported parameter/provider - caller falls back to download
        return None
    value = head.get("ChecksumSHA256")
    if not value:
        return None
    try:
        return base64.b64decode(value).hex()
    except Exception:  # pragma: no cover - defensive
        return None


def download_object_sha256(client, *, bucket: str, key: str) -> str:
    """Download the stored object and return the SHA-256 of the actual bytes."""
    response = client.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    digest = hashlib.sha256()
    while True:
        chunk = body.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def verify_uploaded_backup(
    client,
    *,
    bucket: str,
    key: str,
    expected_size: int,
    expected_sha256: str,
) -> None:
    """Confirm the *actual stored content* matches the local artifact.

    Object metadata is never treated as proof of integrity. Verification has two
    independent stages:

    1. The server-reported object size must match the local artifact.
    2. The object's true SHA-256 must match. When the provider exposes a
       server-computed whole-object checksum that agrees, that short-circuits; in every
       other case the stored bytes are downloaded and hashed, so a provider that reports
       no checksum (or a composite/partial one) can never mask corrupted content.

    Any mismatch removes the unverified object and raises :class:`VerificationError`
    *before* retention is allowed to run.
    """
    head = client.head_object(Bucket=bucket, Key=key)
    stored_size = int(head.get("ContentLength", -1))
    if stored_size != expected_size:
        _delete_object_best_effort(client, bucket=bucket, key=key)
        raise VerificationError(
            "Uploaded backup failed verification (size {}!={}).".format(stored_size, expected_size)
        )

    native = _native_checksum_sha256(client, bucket=bucket, key=key)
    if native is not None and native == expected_sha256:
        return

    actual = download_object_sha256(client, bucket=bucket, key=key)
    if actual != expected_sha256:
        _delete_object_best_effort(client, bucket=bucket, key=key)
        raise VerificationError(
            "Uploaded backup failed verification (stored content sha256 does not match "
            "the local artifact)."
        )


def list_stored_backups(client, *, bucket: str, prefix: str) -> List[StoredBackup]:
    """List existing backup artifacts under ``prefix`` (paginated)."""
    normalized = prefix if prefix.endswith("/") or not prefix else prefix + "/"
    backups: List[StoredBackup] = []
    token = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": normalized}
        if token:
            kwargs["ContinuationToken"] = token
        response = client.list_objects_v2(**kwargs)
        for entry in response.get("Contents", []) or []:
            backups.append(
                StoredBackup(
                    key=entry["Key"],
                    last_modified=entry.get("LastModified") or utc_now(),
                    size=int(entry.get("Size", 0)),
                )
            )
        if not response.get("IsTruncated"):
            break
        token = response.get("NextContinuationToken")
    return backups


def prune_backups(client, *, bucket: str, keys: Sequence[str]) -> List[str]:
    """Delete the given keys in batches of 1000. Returns the keys actually pruned."""
    keys = list(keys)
    for start in range(0, len(keys), 1000):
        batch = keys[start : start + 1000]
        client.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
        )
    return keys


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def run_backup(
    config: BackupConfig,
    *,
    runner: CommandRunner,
    s3_client=None,
    clock: Callable[[], datetime] = utc_now,
) -> BackupResult:
    """Run the full backup pipeline. Returns a :class:`BackupResult` on success.

    Retention runs *only* after the artifact has been uploaded and verified, so a
    failure at any earlier step leaves existing backups untouched.
    """
    redactor = SecretRedactor(config.secrets)
    client = s3_client if s3_client is not None else build_s3_client(config)

    with tempfile.TemporaryDirectory(dir=config.tmp_dir) as tmp_dir:
        tmp = Path(tmp_dir)
        dump_path = tmp / "tourpie.pgcustom"
        encrypted_path = tmp / "tourpie.pgcustom.age"

        logger.info("Starting PostgreSQL logical backup (custom format).")
        dump_database(config, dump_path, runner=runner, redactor=redactor)

        logger.info("Encrypting dump with age before upload.")
        encrypt_dump(config, dump_path, encrypted_path, runner=runner, redactor=redactor)

        digest = sha256_file(encrypted_path)
        size = encrypted_path.stat().st_size
        key = backup_object_key(config.s3_prefix, clock())
        logger.info("Uploading encrypted backup (%d bytes).", size)

        upload_backup(client, bucket=config.s3_bucket, key=key, path=encrypted_path, sha256=digest)
        verify_uploaded_backup(
            client,
            bucket=config.s3_bucket,
            key=key,
            expected_size=size,
            expected_sha256=digest,
        )
        logger.info("Backup verified: %s", key)

        # Retention - only reached after a verified upload.
        stored = list_stored_backups(client, bucket=config.s3_bucket, prefix=config.s3_prefix)
        keep = select_keys_to_keep(
            stored,
            daily=config.retention_daily,
            weekly=config.retention_weekly,
            monthly=config.retention_monthly,
        )
        prune_keys = [backup.key for backup in stored if backup.key not in keep]
        pruned: List[str] = []
        if prune_keys:
            pruned = prune_backups(client, bucket=config.s3_bucket, keys=prune_keys)
            logger.info("Pruned %d expired backup(s).", len(pruned))

    return BackupResult(key=key, size=size, sha256=digest, pruned=pruned)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Back up the TourPie PostgreSQL database.")
    parser.add_argument("--keep-daily", type=int, default=None, help="daily retention count")
    parser.add_argument("--keep-weekly", type=int, default=None, help="weekly retention count")
    parser.add_argument("--keep-monthly", type=int, default=None, help="monthly retention count")
    parser.add_argument("--prefix", default=None, help="override the object key prefix")
    parser.add_argument("--verbose", action="store_true", help="enable debug logging")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate configuration and exit without dumping, uploading or pruning",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        config = BackupConfig.from_env()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 2

    if args.keep_daily is not None or args.keep_weekly is not None or args.keep_monthly is not None:
        from dataclasses import replace

        config = replace(
            config,
            retention_daily=args.keep_daily if args.keep_daily is not None else config.retention_daily,
            retention_weekly=args.keep_weekly if args.keep_weekly is not None else config.retention_weekly,
            retention_monthly=args.keep_monthly if args.keep_monthly is not None else config.retention_monthly,
        )
    if args.prefix:
        from dataclasses import replace

        config = replace(config, s3_prefix=args.prefix)

    if args.dry_run:
        logger.info("Dry run: configuration valid; no backup performed.")
        return 0

    try:
        result = run_backup(config, runner=subprocess.run)
    except BackupError as exc:
        logger.error("Backup failed: %s", SecretRedactor(config.secrets).redact(exc))
        return 1
    logger.info(
        "Backup complete: key=%s size=%d pruned=%d",
        result.key,
        result.size,
        len(result.pruned),
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
