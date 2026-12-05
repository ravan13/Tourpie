"""Shared file-storage abstraction for TourPie.

Two interchangeable providers are supported and selected through the
``STORAGE_PROVIDER`` environment variable:

* ``local`` (default for development) - files live on the local filesystem under
  ``STORAGE_DIR``. The default root is the ``backend`` directory, so logical keys
  such as ``uploads/agency_applications/1/license.pdf`` keep the exact on-disk
  layout used before this abstraction existed.
* ``r2`` - Cloudflare R2 through its S3-compatible API (boto3).

Credentials are never hardcoded: the R2 provider reads them from the environment
and refuses to start when they are missing.

Files carry a visibility (``public`` / ``private``). Local private files have no
public URL and are only reachable through authenticated routes. R2 exposes private
objects through a time-limited presigned URL when a caller explicitly asks for one,
but the upload API never persists that URL: it stores the stable storage key so a
document link can never expire.

The module also hosts the provider-independent primitives reused across upload
surfaces: magic-byte sniffing, sanitized flat filenames, media-type mapping,
streamed writes with a size ceiling, and storage-key containment.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import BinaryIO, Dict, Mapping, Optional

from dotenv import load_dotenv

# Load backend/.env (and the repository-level .env) exactly like app.database, so the
# storage configuration is available regardless of which module is imported first.
_BACKEND_DIR = Path(__file__).resolve().parents[2]
load_dotenv(_BACKEND_DIR / ".env", override=False)
load_dotenv(_BACKEND_DIR.parent / ".env", override=False)

# --- Provider selection -----------------------------------------------------------
STORAGE_PROVIDER_LOCAL = "local"
STORAGE_PROVIDER_R2 = "r2"
DEFAULT_STORAGE_PROVIDER = STORAGE_PROVIDER_LOCAL
SUPPORTED_STORAGE_PROVIDERS = (STORAGE_PROVIDER_LOCAL, STORAGE_PROVIDER_R2)

# --- Visibility -------------------------------------------------------------------
VISIBILITY_PUBLIC = "public"
VISIBILITY_PRIVATE = "private"
SUPPORTED_VISIBILITIES = (VISIBILITY_PUBLIC, VISIBILITY_PRIVATE)

# --- Defaults ---------------------------------------------------------------------
DEFAULT_CHUNK_BYTES = 64 * 1024
DEFAULT_UPLOAD_HEADER_BYTES = 16
DEFAULT_R2_REGION = "auto"
DEFAULT_PRESIGNED_URL_EXPIRY_SECONDS = 900

# --- Shared content-type tables ---------------------------------------------------
# Canonical, reusable MIME <-> extension mappings. Upload policies reference these so
# the same allow-lists back every upload surface instead of being redefined per router.
DOCUMENT_MIME_EXTENSIONS = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
IMAGE_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
MIME_TYPE_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "application/x-pdf": "application/pdf",
}
# Only these types may ever be served inline; anything else is sent as a binary
# download so a mislabeled file (html/svg) can never be rendered as markup.
MEDIA_TYPES_BY_EXTENSION = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


class StorageError(Exception):
    """Base class for storage failures."""


class FileTooLargeError(StorageError):
    """Raised when an upload exceeds the configured size ceiling."""


class InvalidStorageKeyError(StorageError):
    """Raised when a storage key is empty, absolute or escapes the storage root."""


class UploadValidationError(StorageError):
    """Raised when an upload fails content-type, size or filename validation."""


# --------------------------------------------------------------------------------- #
# Provider-independent primitives
# --------------------------------------------------------------------------------- #
def sniff_content_type(header: bytes) -> Optional[str]:
    """Detect the real file type from magic bytes.

    The client-supplied MIME type is never trusted; only signatures recognized here
    are servable, so a mislabeled file (for example HTML/SVG markup) is rejected.
    """
    if header.startswith(b"%PDF-"):
        return "application/pdf"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    return None


def safe_filename(filename: str, detected_type: str, allowed_types: Mapping[str, str]) -> str:
    """Build a flat, sanitized file name: no directories, no traversal, canonical extension.

    ``allowed_types`` maps a detected content type to its canonical extension, so the
    stored extension always reflects the detected content rather than the caller's name.
    """
    base = (filename or "").replace("\\", "/").split("/")[-1]
    stem = Path(base).stem
    cleaned = "".join(ch for ch in stem if ch.isalnum() or ch in (".", "_", "-")).strip("._-")
    if not cleaned:
        cleaned = "document"
    return f"{cleaned[:80]}{allowed_types[detected_type]}"


def media_type_for(name, media_types: Mapping[str, str]) -> str:
    """Map a file name/key to a safe media type, defaulting to a binary download.

    Only types listed in ``media_types`` may ever be served inline; anything else is
    reported as ``application/octet-stream`` so it can never be rendered as markup.
    """
    suffix = Path(str(name)).suffix.lower()
    return media_types.get(suffix, "application/octet-stream")


def validate_upload(
    source: BinaryIO,
    *,
    filename: str,
    declared_type: Optional[str],
    size: Optional[int],
    allowed_types: Mapping[str, str],
    max_bytes: Optional[int],
    field: str = "file",
    header_bytes: int = DEFAULT_UPLOAD_HEADER_BYTES,
) -> "tuple[str, str]":
    """Validate an upload against an allow-list and return ``(detected_type, safe_name)``.

    The client-supplied MIME type is only ever cross-checked, never trusted: the real
    type is derived from magic bytes. ``allowed_types`` maps the permitted detected
    types to their canonical extension, so the returned file name always reflects the
    detected content. Raises :class:`UploadValidationError` with a stable, field-scoped
    message so every router can surface a consistent HTTP 400 without re-implementing
    this check. The declared ``size`` is checked here; the authoritative ceiling is
    enforced again while streaming to the provider.
    """
    declared = (declared_type or "").strip().lower()
    declared = MIME_TYPE_ALIASES.get(declared, declared)
    if declared and declared not in ("", "application/octet-stream") and declared not in allowed_types:
        raise UploadValidationError(f"Unsupported file type for {field}")
    if isinstance(size, int) and max_bytes is not None and size > max_bytes:
        raise UploadValidationError(f"File is too large for {field}")
    try:
        source.seek(0)
        header = source.read(header_bytes)
        source.seek(0)
    except Exception as exc:
        raise UploadValidationError(f"Invalid file for {field}") from exc

    detected = sniff_content_type(header)
    if not detected or detected not in allowed_types:
        raise UploadValidationError(f"Unsupported file type for {field}")
    if declared and declared != "application/octet-stream" and declared != detected:
        raise UploadValidationError(f"File type does not match its content for {field}")
    return detected, safe_filename(filename, detected, allowed_types)


def is_within(base: Path, target: Path) -> bool:
    """True when ``target`` resolves to ``base`` or a path nested inside it."""
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def copy_stream_to_path(
    source: BinaryIO,
    dest: Path,
    *,
    max_bytes: Optional[int] = None,
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
) -> int:
    """Stream ``source`` to ``dest``, aborting past ``max_bytes`` and removing partial files.

    Returns the number of bytes written. On any failure the (possibly partial) target
    is deleted so a rejected upload never leaves an incomplete file behind.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    try:
        if hasattr(source, "seek"):
            source.seek(0)
        with dest.open("wb") as handle:
            while True:
                chunk = source.read(chunk_bytes)
                if not chunk:
                    break
                written += len(chunk)
                if max_bytes is not None and written > max_bytes:
                    raise FileTooLargeError("upload exceeds the configured size limit")
                handle.write(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return written


def normalize_key(key: str) -> str:
    """Validate and normalize a logical storage key (``a/b/c.pdf``).

    Absolute paths, empty keys and ``.`` / ``..`` segments are rejected so a key can
    never address a location outside the storage namespace.
    """
    candidate = (key or "").replace("\\", "/").strip()
    if not candidate:
        raise InvalidStorageKeyError("empty storage key")
    if candidate.startswith("/") or Path(candidate).is_absolute():
        raise InvalidStorageKeyError("storage key must be relative")
    parts = [part for part in candidate.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise InvalidStorageKeyError("storage key escapes the storage root")
    return "/".join(parts)


def resolve_local_path(root: Path, key: str) -> Path:
    """Resolve a key to an absolute path contained inside ``root``.

    Raises :class:`InvalidStorageKeyError` for malformed or escaping keys, so providers
    never read or write outside their root.
    """
    normalized = normalize_key(key)
    root_resolved = root.resolve()
    target = (root_resolved / Path(*normalized.split("/"))).resolve()
    if target == root_resolved or not is_within(root_resolved, target):
        raise InvalidStorageKeyError("storage key escapes the storage root")
    return target


# --------------------------------------------------------------------------------- #
# Provider interface
# --------------------------------------------------------------------------------- #
class StorageBackend(ABC):
    """Common interface implemented by every storage provider."""

    name: str = ""

    @abstractmethod
    def save(
        self,
        key: str,
        source: BinaryIO,
        *,
        content_type: Optional[str] = None,
        max_bytes: Optional[int] = None,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES,
        visibility: str = VISIBILITY_PRIVATE,
        overwrite: bool = True,
    ) -> str:
        """Persist ``source`` under ``key`` and return the stored key."""

    @abstractmethod
    def open(self, key: str) -> BinaryIO:
        """Return a readable binary stream for ``key``."""

    @abstractmethod
    def exists(self, key: str) -> bool:
        """True when ``key`` exists."""

    @abstractmethod
    def delete(self, key: str) -> bool:
        """Delete ``key``; return True when a file was removed."""

    @abstractmethod
    def url(self, key: str, *, visibility: str = VISIBILITY_PRIVATE, expires_in: Optional[int] = None) -> Optional[str]:
        """Return a public URL, or None when the object has no direct URL."""

    @abstractmethod
    def local_path(self, key: str) -> Optional[Path]:
        """Return the on-disk path for ``key`` (local provider only), else None."""


class LocalStorage(StorageBackend):
    """Filesystem provider; the development default."""

    name = STORAGE_PROVIDER_LOCAL

    def __init__(self, root: Path, public_base_url: str = "") -> None:
        self.root = Path(root).resolve()
        self.public_base_url = (public_base_url or "").strip().rstrip("/")

    def local_path(self, key: str) -> Optional[Path]:
        try:
            return resolve_local_path(self.root, key)
        except InvalidStorageKeyError:
            return None

    def save(
        self,
        key: str,
        source: BinaryIO,
        *,
        content_type: Optional[str] = None,
        max_bytes: Optional[int] = None,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES,
        visibility: str = VISIBILITY_PRIVATE,
        overwrite: bool = True,
    ) -> str:
        dest = resolve_local_path(self.root, key)
        if not overwrite and dest.exists():
            raise StorageError(f"storage key already exists: {key}")
        copy_stream_to_path(source, dest, max_bytes=max_bytes, chunk_bytes=chunk_bytes)
        return normalize_key(key)

    def open(self, key: str) -> BinaryIO:
        return resolve_local_path(self.root, key).open("rb")

    def exists(self, key: str) -> bool:
        path = self.local_path(key)
        return bool(path and path.is_file())

    def delete(self, key: str) -> bool:
        path = self.local_path(key)
        if path and path.is_file():
            path.unlink()
            return True
        return False

    def url(
        self,
        key: str,
        *,
        visibility: str = VISIBILITY_PRIVATE,
        expires_in: Optional[int] = None,
    ) -> Optional[str]:
        normalized = normalize_key(key)
        if visibility != VISIBILITY_PUBLIC:
            # Private local files are only reachable through authenticated routes.
            return None
        if self.public_base_url:
            return f"{self.public_base_url}/{normalized}"
        return normalized


class _BoundedReader:
    """Read-through wrapper that raises once ``max_bytes`` is exceeded.

    Used for streaming uploads to a remote provider where the size cannot be checked
    from a local file handle.
    """

    def __init__(self, source: BinaryIO, max_bytes: int) -> None:
        self._source = source
        self._max_bytes = max_bytes
        self._read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._source.read(size)
        if chunk:
            self._read += len(chunk)
            if self._read > self._max_bytes:
                raise FileTooLargeError("upload exceeds the configured size limit")
        return chunk

    def seek(self, *args, **kwargs):
        if hasattr(self._source, "seek"):
            result = self._source.seek(*args, **kwargs)
        else:
            result = 0
        self._read = 0
        return result


def _import_boto_errors():
    """Return the ``(ClientError, BotoCoreError)`` classes from botocore.

    boto3 is an optional dependency, so it is imported lazily; when it is unavailable
    a :class:`StorageError` is raised so callers map it to a clean response instead of
    leaking an ``ImportError``.
    """
    try:
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise StorageError(
            "boto3 is required for the R2 storage provider; install it with 'pip install boto3'"
        ) from exc
    return ClientError, BotoCoreError


class R2Storage(StorageBackend):
    """Cloudflare R2 provider using the S3-compatible API (boto3)."""

    name = STORAGE_PROVIDER_R2

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = DEFAULT_R2_REGION,
        public_url: str = "",
    ) -> None:
        self.endpoint_url = endpoint_url
        self.bucket = bucket
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self.region = region or DEFAULT_R2_REGION
        self.public_url = (public_url or "").strip().rstrip("/")
        self._client = None

    def _client_or_create(self):
        if self._client is None:
            try:
                import boto3
                from botocore.config import Config
            except ImportError as exc:  # pragma: no cover - depends on optional dependency
                raise StorageError(
                    "boto3 is required for the R2 storage provider; install it with 'pip install boto3'"
                ) from exc
            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint_url,
                aws_access_key_id=self._access_key_id,
                aws_secret_access_key=self._secret_access_key,
                region_name=self.region,
                config=Config(signature_version="s3v4"),
            )
        return self._client

    def save(
        self,
        key: str,
        source: BinaryIO,
        *,
        content_type: Optional[str] = None,
        max_bytes: Optional[int] = None,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES,
        visibility: str = VISIBILITY_PRIVATE,
        overwrite: bool = True,
    ) -> str:
        normalized = normalize_key(key)
        reader: BinaryIO = source if max_bytes is None else _BoundedReader(source, max_bytes)
        extra_args = {"ContentType": content_type} if content_type else None
        client = self._client_or_create()
        client_err, boto_err = _import_boto_errors()
        try:
            client.upload_fileobj(reader, self.bucket, normalized, ExtraArgs=extra_args)
        except client_err as exc:
            raise StorageError(f"R2 upload failed for {normalized!r}: {exc}") from exc
        except boto_err as exc:
            raise StorageError(f"R2 upload failed for {normalized!r}: {exc}") from exc
        return normalized

    def open(self, key: str) -> BinaryIO:
        normalized = normalize_key(key)
        client = self._client_or_create()
        client_err, boto_err = _import_boto_errors()
        try:
            return client.get_object(Bucket=self.bucket, Key=normalized)["Body"]
        except (client_err, boto_err) as exc:
            raise StorageError(f"R2 download failed for {normalized!r}: {exc}") from exc

    def exists(self, key: str) -> bool:
        normalized = normalize_key(key)
        client = self._client_or_create()
        client_err, boto_err = _import_boto_errors()
        try:
            client.head_object(Bucket=self.bucket, Key=normalized)
            return True
        except client_err as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                return False
            raise StorageError(f"R2 head failed for {normalized!r}: {exc}") from exc
        except boto_err as exc:
            raise StorageError(f"R2 head failed for {normalized!r}: {exc}") from exc

    def delete(self, key: str) -> bool:
        normalized = normalize_key(key)
        client = self._client_or_create()
        client_err, boto_err = _import_boto_errors()
        try:
            client.delete_object(Bucket=self.bucket, Key=normalized)
        except (client_err, boto_err) as exc:
            raise StorageError(f"R2 delete failed for {normalized!r}: {exc}") from exc
        return True

    def url(
        self,
        key: str,
        *,
        visibility: str = VISIBILITY_PRIVATE,
        expires_in: Optional[int] = None,
    ) -> Optional[str]:
        normalized = normalize_key(key)
        if visibility == VISIBILITY_PUBLIC:
            if not self.public_url:
                raise StorageError("R2_PUBLIC_URL must be set to build public URLs")
            return f"{self.public_url}/{normalized}"
        return self._client_or_create().generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": normalized},
            ExpiresIn=expires_in or presigned_url_expiry_seconds(),
        )

    def local_path(self, key: str) -> Optional[Path]:
        return None


# --------------------------------------------------------------------------------- #
# Configuration and factory
# --------------------------------------------------------------------------------- #
def resolve_provider_name(provider: Optional[str] = None) -> str:
    """Resolve the active provider name from an explicit value or the environment."""
    name = (provider if provider is not None else os.getenv("STORAGE_PROVIDER") or DEFAULT_STORAGE_PROVIDER)
    name = name.strip().lower()
    if name not in SUPPORTED_STORAGE_PROVIDERS:
        raise StorageError(
            f"Unsupported STORAGE_PROVIDER {name!r}; expected one of: "
            + ", ".join(SUPPORTED_STORAGE_PROVIDERS)
        )
    return name


def default_local_storage_dir() -> Path:
    """Root of the local provider.

    Defaults to the ``backend`` directory so existing logical keys (which already
    start with ``uploads/``) resolve to the same on-disk layout as before.
    """
    raw = (os.getenv("STORAGE_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return _BACKEND_DIR


def presigned_url_expiry_seconds() -> int:
    raw = (os.getenv("R2_PRESIGNED_URL_EXPIRY") or "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else DEFAULT_PRESIGNED_URL_EXPIRY_SECONDS


def build_storage(provider: str) -> StorageBackend:
    """Instantiate the provider named by ``provider``.

    Raises :class:`StorageError` when a provider is unknown or when the R2 provider is
    selected without its required (never hardcoded) credentials.
    """
    if provider == STORAGE_PROVIDER_LOCAL:
        return LocalStorage(
            root=default_local_storage_dir(),
            public_base_url=os.getenv("STORAGE_PUBLIC_BASE_URL") or "",
        )

    if provider == STORAGE_PROVIDER_R2:
        required = {
            "R2_ENDPOINT_URL": os.getenv("R2_ENDPOINT_URL"),
            "R2_BUCKET": os.getenv("R2_BUCKET"),
            "R2_ACCESS_KEY_ID": os.getenv("R2_ACCESS_KEY_ID"),
            "R2_SECRET_ACCESS_KEY": os.getenv("R2_SECRET_ACCESS_KEY"),
        }
        missing = [name for name, value in required.items() if not (value or "").strip()]
        if missing:
            raise StorageError("Missing required R2 configuration: " + ", ".join(missing))
        return R2Storage(
            endpoint_url=required["R2_ENDPOINT_URL"].strip(),
            bucket=required["R2_BUCKET"].strip(),
            access_key_id=required["R2_ACCESS_KEY_ID"].strip(),
            secret_access_key=required["R2_SECRET_ACCESS_KEY"].strip(),
            region=(os.getenv("R2_REGION") or DEFAULT_R2_REGION).strip(),
            public_url=os.getenv("R2_PUBLIC_URL") or "",
        )

    raise StorageError(
        f"Unsupported storage provider {provider!r}; expected one of: "
        + ", ".join(SUPPORTED_STORAGE_PROVIDERS)
    )


_STORAGE_CACHE: Dict[str, StorageBackend] = {}


def get_storage(provider: Optional[str] = None) -> StorageBackend:
    """Return the active storage backend, building and caching it on first use.

    Pass ``provider`` to force a specific provider (used by tests); otherwise the
    provider is resolved from ``STORAGE_PROVIDER`` each call.
    """
    name = resolve_provider_name(provider)
    store = _STORAGE_CACHE.get(name)
    if store is None:
        store = build_storage(name)
        _STORAGE_CACHE[name] = store
    return store


def reset_storage_cache() -> None:
    """Drop cached providers so configuration changes take effect."""
    _STORAGE_CACHE.clear()
