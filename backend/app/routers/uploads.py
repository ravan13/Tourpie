"""Generic authenticated upload API and secure file serving.

Builds on :mod:`app.services.storage` so the same provider selection, magic-byte
validation and streamed writes that back the agency application flow also back every
upload. Three policies exist, and their **visibility is decided on the server** - the
client can never request one:

* ``agency_media``     - public, images only, stored under ``uploads/agency_media/<agency_id>``.
* ``package_image``    - public, images only, stored under ``uploads/packages/<agency_id>``.
* ``booking_document`` - private, documents only, stored under
  ``uploads/booking_documents/<user_id>``.

Callers select a policy with the ``purpose`` field. An omitted or unknown purpose fails
closed to the private ``booking_document`` policy, so an upload is never exposed publicly
by accident. There is deliberately no ``visibility`` input.

Private files are never served directly: ``GET /uploads/files/<key>`` re-checks the
caller's access to the booking that references the key (reusing the trip marketplace
booking authorization) before streaming the object through :meth:`StorageBackend.open`.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from typing import Mapping, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session

from .. import database, models
from ..deps import _role_value, get_current_user, get_optional_user, require_approved_agency
from ..services import storage
from . import trip_marketplace

router = APIRouter()

# Roles allowed to attach private booking documents, matching the booking document link
# endpoint in ``trip_marketplace``.
STAFF_ROLES = ("agency", "admin")

# --- Policies ---------------------------------------------------------------------
UPLOAD_PURPOSE_AGENCY_MEDIA = "agency_media"
UPLOAD_PURPOSE_PACKAGE_IMAGE = "package_image"
UPLOAD_PURPOSE_BOOKING_DOCUMENT = "booking_document"
# Fail closed: an upload that does not name a policy is treated as a private document so
# nothing is ever published without an explicit, server-validated intent.
DEFAULT_UPLOAD_PURPOSE = UPLOAD_PURPOSE_BOOKING_DOCUMENT

_PURPOSE_ALIASES = {
    "media": UPLOAD_PURPOSE_AGENCY_MEDIA,
    "agencymedia": UPLOAD_PURPOSE_AGENCY_MEDIA,
    "package": UPLOAD_PURPOSE_PACKAGE_IMAGE,
    "packageimage": UPLOAD_PURPOSE_PACKAGE_IMAGE,
    "document": UPLOAD_PURPOSE_BOOKING_DOCUMENT,
    "documents": UPLOAD_PURPOSE_BOOKING_DOCUMENT,
    "booking": UPLOAD_PURPOSE_BOOKING_DOCUMENT,
    "bookingdocument": UPLOAD_PURPOSE_BOOKING_DOCUMENT,
}

MAX_AGENCY_MEDIA_UPLOAD_BYTES = max(
    1024, int(os.getenv("MAX_AGENCY_MEDIA_UPLOAD_BYTES", str(20 * 1024 * 1024)))
)
MAX_PACKAGE_IMAGE_UPLOAD_BYTES = max(
    1024, int(os.getenv("MAX_PACKAGE_IMAGE_UPLOAD_BYTES", str(10 * 1024 * 1024)))
)
MAX_BOOKING_DOCUMENT_UPLOAD_BYTES = max(
    1024, int(os.getenv("MAX_BOOKING_DOCUMENT_UPLOAD_BYTES", str(10 * 1024 * 1024)))
)


@dataclass(frozen=True)
class UploadPolicy:
    """Server-side rules for one upload category.

    ``visibility`` is fixed here and never derived from the request, so a caller cannot
    escalate a private document into a public object.
    """

    name: str
    visibility: str
    allowed_types: Mapping[str, str]  # detected MIME -> canonical extension
    max_bytes: int
    key_prefix: str
    require_agency: bool


UPLOAD_POLICIES = {
    UPLOAD_PURPOSE_AGENCY_MEDIA: UploadPolicy(
        name=UPLOAD_PURPOSE_AGENCY_MEDIA,
        visibility=storage.VISIBILITY_PUBLIC,
        allowed_types=storage.IMAGE_MIME_EXTENSIONS,
        max_bytes=MAX_AGENCY_MEDIA_UPLOAD_BYTES,
        key_prefix="uploads/agency_media",
        require_agency=True,
    ),
    UPLOAD_PURPOSE_PACKAGE_IMAGE: UploadPolicy(
        name=UPLOAD_PURPOSE_PACKAGE_IMAGE,
        visibility=storage.VISIBILITY_PUBLIC,
        allowed_types=storage.IMAGE_MIME_EXTENSIONS,
        max_bytes=MAX_PACKAGE_IMAGE_UPLOAD_BYTES,
        key_prefix="uploads/packages",
        require_agency=True,
    ),
    UPLOAD_PURPOSE_BOOKING_DOCUMENT: UploadPolicy(
        name=UPLOAD_PURPOSE_BOOKING_DOCUMENT,
        visibility=storage.VISIBILITY_PRIVATE,
        allowed_types=storage.DOCUMENT_MIME_EXTENSIONS,
        max_bytes=MAX_BOOKING_DOCUMENT_UPLOAD_BYTES,
        key_prefix="uploads/booking_documents",
        require_agency=False,
    ),
}


def _resolve_policy(purpose: Optional[str]) -> UploadPolicy:
    """Map the requested (or default) purpose to a fixed server-side policy."""
    raw = (purpose or "").strip().lower().replace("-", "_")
    if not raw:
        raw = DEFAULT_UPLOAD_PURPOSE
    canonical = _PURPOSE_ALIASES.get(raw, _PURPOSE_ALIASES.get(raw.replace("_", ""), raw))
    policy = UPLOAD_POLICIES.get(canonical)
    if policy is None:
        raise HTTPException(status_code=400, detail="Unsupported upload purpose")
    return policy


def _policy_for_key(key: str) -> Optional[UploadPolicy]:
    for policy in UPLOAD_POLICIES.values():
        if key == policy.key_prefix or key.startswith(policy.key_prefix + "/"):
            return policy
    return None


def _served_url(store: storage.StorageBackend, key: str, policy: UploadPolicy) -> str:
    """Return the stable reference the client persists as ``file_url``.

    Public keys resolve to their provider public URL. Private keys always resolve to
    the internal storage key - never a time-limited presigned URL - so a persisted
    document link cannot expire; private reads instead go through the
    authorization-checked ``GET /uploads/files/<key>`` route. Both fall back to the key.
    """
    if policy.visibility != storage.VISIBILITY_PUBLIC:
        return key
    try:
        served = store.url(key, visibility=policy.visibility)
    except storage.StorageError:
        served = None
    return served or key


def _authorize_private_upload(db: Session, user: models.User, key: str) -> None:
    """Authorize read access to a private upload through the booking that references it.

    The key must be referenced by a trip booking document; access is then decided by the
    shared booking authorization, so only the booking's customer, the owning agency or an
    admin can read it. Unreferenced keys fail closed with 404.
    """
    doc = (
        db.query(models.TripBookingDocument)
        .filter(
            or_(
                models.TripBookingDocument.file_url == key,
                models.TripBookingDocument.file_url == "/" + key,
            )
        )
        .first()
    )
    if doc is None:
        raise HTTPException(status_code=404, detail="File not found")
    booking = db.query(models.TripBooking).filter(models.TripBooking.id == doc.booking_id).first()
    if booking is None:
        raise HTTPException(status_code=404, detail="File not found")
    trip_marketplace._require_booking_access(db, user, booking)


@router.post("/file")
def upload_file(
    file: UploadFile = File(...),
    purpose: Optional[str] = Form(None),
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    """Accept a multipart upload under a server-side policy and return its URL.

    Responds with the contract the frontend already consumes:
    ``{"url": "...", "file_url": "..."}``.
    """
    policy = _resolve_policy(purpose)

    # Authorization: public agency media / package images require an *active* agency
    # owned by the caller; private booking documents require the staff roles the booking
    # link endpoint accepts.
    if policy.require_agency:
        owner_id = require_approved_agency(user=user, db=db).id
    else:
        if _role_value(user) not in STAFF_ROLES:
            raise HTTPException(status_code=403, detail="Not allowed to upload this file")
        owner_id = user.id

    try:
        detected, safe_name = storage.validate_upload(
            file.file,
            filename=file.filename or "",
            declared_type=getattr(file, "content_type", None),
            size=getattr(file, "size", None),
            allowed_types=policy.allowed_types,
            max_bytes=policy.max_bytes,
            field="file",
        )
    except storage.UploadValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    key = f"{policy.key_prefix}/{owner_id}/{secrets.token_hex(8)}_{safe_name}"
    store = storage.get_storage()
    try:
        store.save(
            key,
            file.file,
            content_type=detected,
            max_bytes=policy.max_bytes,
            chunk_bytes=storage.DEFAULT_CHUNK_BYTES,
            visibility=policy.visibility,
        )
    except storage.FileTooLargeError as exc:
        raise HTTPException(status_code=400, detail="File is too large") from exc
    except storage.InvalidStorageKeyError as exc:
        raise HTTPException(status_code=400, detail="Invalid storage key") from exc
    except storage.StorageError as exc:
        raise HTTPException(status_code=500, detail="File storage failed") from exc

    url = _served_url(store, key, policy)
    return {"url": url, "file_url": url}


@router.get("/files/{key:path}")
def serve_upload(
    key: str,
    db: Session = Depends(database.get_db),
    user: Optional[models.User] = Depends(get_optional_user),
):
    """Stream a stored upload after containment and authorization checks.

    Public agency media is served anonymously; private booking documents require an
    authenticated caller with access to the booking that references the key.
    """
    # Containment: reject empty/absolute/traversal keys before touching the provider.
    try:
        normalized = storage.normalize_key(key)
    except storage.InvalidStorageKeyError:
        raise HTTPException(status_code=404, detail="File not found")

    policy = _policy_for_key(normalized)
    if policy is None:
        raise HTTPException(status_code=404, detail="File not found")

    if policy.visibility == storage.VISIBILITY_PRIVATE:
        if user is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        _authorize_private_upload(db, user, normalized)

    store = storage.get_storage()
    media_type = storage.media_type_for(normalized, storage.MEDIA_TYPES_BY_EXTENSION)

    if isinstance(store, storage.LocalStorage):
        # Local provider: serve the resolved path directly. ``local_path`` applies the
        # shared containment check (absolute/traversal keys were already rejected by
        # ``normalize_key``), so nothing outside the storage root can be read.
        abs_path = store.local_path(normalized)
        if abs_path is None or not abs_path.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        return FileResponse(
            str(abs_path),
            media_type=media_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    # Remote provider (e.g. R2): stream the object back under a safe media type.
    try:
        exists = store.exists(normalized)
    except storage.StorageError as exc:
        raise HTTPException(status_code=500, detail="File storage failed") from exc
    if not exists:
        raise HTTPException(status_code=404, detail="File not found")

    try:
        stream = store.open(normalized)
    except storage.StorageError as exc:
        raise HTTPException(status_code=500, detail="File storage failed") from exc

    filename = normalized.rsplit("/", 1)[-1]
    return StreamingResponse(
        stream,
        media_type=media_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'inline; filename="{filename}"',
        },
    )
