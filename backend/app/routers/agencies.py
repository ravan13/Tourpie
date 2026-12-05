from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status
from fastapi.security import OAuth2PasswordBearer
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import case, func, or_
from typing import List, Optional
from datetime import datetime, timezone, date, timedelta
from pathlib import Path
from .. import models, schemas, database, auth
from ..deps import _normalize_agency_status, get_current_user, require_approved_agency
from ..privacy import is_anonymized_user
from .packages import _today_utc
import logging
import os
import secrets

router = APIRouter()

# Allowed ``Agency.status`` transitions through the generic ``PUT /agencies/{id}``
# endpoint. The generic endpoint is limited to the suspend / restore pair; every
# lifecycle move that carries side effects or an approval decision must go through
# its dedicated workflow instead:
#   * ``pending -> active``   only via ``POST /agencies/applications/{id}/approve``
#   * ``pending -> rejected`` only via ``POST /agencies/applications/{id}/reject``
#   * any ``-> deleted``      only via ``DELETE /agencies/{id}`` (bans users,
#     demotes roles, archives packages and anonymizes the agency)
# Any pair not listed here is rejected, so the generic update can never bypass
# those workflows and ``deleted`` stays terminal.
_ALLOWED_AGENCY_STATUS_TRANSITIONS = {
    (models.AgencyStatus.ACTIVE.value, models.AgencyStatus.SUSPENDED.value),
    (models.AgencyStatus.SUSPENDED.value, models.AgencyStatus.ACTIVE.value),
}

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="users/login")

OTP_EXPIRE_MINUTES = int(os.getenv("OTP_EXPIRE_MINUTES", "5"))
EMAIL_VERIFICATION_LINK_EXPIRE_HOURS = int(os.getenv("EMAIL_VERIFICATION_LINK_EXPIRE_HOURS", "24"))

# Agency verification documents are stored on disk: bound their size, stream the writes and
# accept only file types confirmed by magic bytes (the client MIME type is never trusted).
MAX_APPLICATION_UPLOAD_BYTES = max(1024, int(os.getenv("MAX_AGENCY_UPLOAD_BYTES", str(5 * 1024 * 1024))))
UPLOAD_CHUNK_BYTES = 64 * 1024
UPLOAD_HEADER_BYTES = 16
ALLOWED_UPLOAD_TYPES = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
UPLOAD_TYPE_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "application/x-pdf": "application/pdf"}
UPLOAD_DIR_ROOT = Path(__file__).resolve().parent.parent.parent
UPLOAD_STORAGE_ROOT = UPLOAD_DIR_ROOT / "uploads"
# Only these types may ever be served inline; anything else is sent as a binary download so a
# mislabeled file (html/svg) can never be rendered as markup by the browser.
UPLOAD_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

def _document_media_type(path: Path) -> str:
    return UPLOAD_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")

def _sniff_upload_type(header: bytes) -> Optional[str]:
    """Detect the real file type from magic bytes."""
    if header.startswith(b"%PDF-"):
        return "application/pdf"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    return None

def _safe_upload_name(filename: str, detected_type: str) -> str:
    """Build a flat, sanitized file name: no directories, no traversal, canonical extension."""
    base = (filename or "").replace("\\", "/").split("/")[-1]
    stem = Path(base).stem
    cleaned = "".join(ch for ch in stem if ch.isalnum() or ch in (".", "_", "-")).strip("._-")
    if not cleaned:
        cleaned = "document"
    return f"{cleaned[:80]}{ALLOWED_UPLOAD_TYPES[detected_type]}"

def _validate_application_upload(upload: UploadFile, *, field: str) -> tuple[str, str]:
    """Validate an agency verification document before any database write happens."""
    declared = (getattr(upload, "content_type", None) or "").strip().lower()
    declared = UPLOAD_TYPE_ALIASES.get(declared, declared)
    if declared and declared not in ("application/octet-stream", "") and declared not in ALLOWED_UPLOAD_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported file type for {field}")

    declared_size = getattr(upload, "size", None)
    if isinstance(declared_size, int) and declared_size > MAX_APPLICATION_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail=f"File is too large for {field}")

    try:
        upload.file.seek(0)
        header = upload.file.read(UPLOAD_HEADER_BYTES)
        upload.file.seek(0)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid file for {field}") from exc

    detected = _sniff_upload_type(header)
    if not detected:
        raise HTTPException(status_code=400, detail=f"Unsupported file type for {field}")
    if declared and declared not in ("application/octet-stream", "") and declared != detected:
        raise HTTPException(status_code=400, detail=f"File type does not match its content for {field}")

    return detected, _safe_upload_name(upload.filename or "", detected)

def _write_upload_stream(upload: UploadFile, dest: Path) -> None:
    """Stream an upload to disk, aborting past the size limit and removing partial files."""
    written = 0
    upload.file.seek(0)
    try:
        with dest.open("wb") as handle:
            while True:
                chunk = upload.file.read(UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_APPLICATION_UPLOAD_BYTES:
                    raise HTTPException(status_code=400, detail="File is too large")
                handle.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise

def _frontend_base_url() -> str:
    return (os.getenv("FRONTEND_BASE_URL") or os.getenv("NEXT_PUBLIC_SITE_URL") or "http://127.0.0.1:3000").strip().rstrip("/")

def _build_frontend_url(path: str, params: dict[str, str]) -> str:
    from urllib.parse import urlencode

    query = urlencode(params)
    return f"{_frontend_base_url()}{path}{f'?{query}' if query else ''}"

def _generate_email_link_token() -> str:
    return secrets.token_urlsafe(32)

def _record_delivery(
    db: Session,
    user_id: int | None,
    channel: str,
    purpose: str,
    recipient: str,
    status_value: str,
    provider: str | None = None,
    error: str | None = None,
) -> None:
    try:
        row = models.AuthDeliveryLog(
            user_id=user_id,
            channel=channel,
            purpose=purpose,
            recipient=recipient,
            provider=provider,
            status=status_value,
            error=error,
        )
        db.add(row)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            return

def _normalize_phone(phone: str) -> str:
    raw = (phone or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Phone number is required")
    cleaned = "".join(ch for ch in raw if ch.isdigit() or ch == "+")
    if not cleaned.startswith("+"):
        raise HTTPException(status_code=400, detail="Invalid phone number")
    digits = cleaned[1:]
    if not digits.isdigit() or len(digits) < 8 or len(digits) > 15:
        raise HTTPException(status_code=400, detail="Invalid phone number")
    return f"+{digits}"

def _phone_verification_sms(lang: str, code: str, minutes: int) -> str:
    brand = getattr(auth, "BRAND_NAME", "TourPie")
    if lang == "ru":
        return f"{brand}: код подтверждения телефона {code}. Действует {minutes} мин."
    if lang == "az":
        return f"{brand}: telefon təsdiq kodu {code}. {minutes} dəq etibarlıdır."
    if lang == "tr":
        return f"{brand}: telefon doğrulama kodu {code}. {minutes} dk geçerli."
    return f"{brand}: your phone verification code is {code}. Expires in {minutes} minutes."

def _role_value(user: models.User) -> str:
    return user.role.value if hasattr(user.role, "value") else str(user.role)

def require_admin(user: models.User) -> None:
    if _role_value(user) != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")

def require_agency_or_admin(user: models.User, agency_id: int) -> None:
    role_value = _role_value(user)
    if role_value == "admin":
        return
    if role_value != "agency" or not user.agency_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    if int(user.agency_id) != int(agency_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")

def _resolve_operational_agency(
    db: Session, user: models.User, agency_id: int
) -> Optional[models.Agency]:
    """Authorize an agency-operational request and resolve its target agency.

    Admins may operate on any agency, so they resolve to ``None`` and the caller
    keeps using the path ``agency_id`` (unchanged admin behaviour). An agency user
    is delegated to the shared ``require_approved_agency`` dependency: access is
    only allowed when the caller owns the referenced agency *and* that agency is
    ``active``. Pending, rejected, suspended, deleted, missing and mismatched
    agencies are rejected with HTTP 403, and the path ``agency_id`` must match the
    caller's own agency (a mismatch is refused as ``Not allowed``).

    The returned ``Agency`` lets protected endpoints skip a redundant existence
    lookup. This helper never weakens the checks: it only tightens the agency
    branch, never the admin branch.
    """
    if _role_value(user) == "admin":
        return None
    agency = require_approved_agency(user=user, db=db)
    if int(agency.id) != int(agency_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")
    return agency

@router.get("/", response_model=List[schemas.AgencyPublic])
def get_agencies(skip: int = 0, limit: int = 100, db: Session = Depends(database.get_db)):
    # Public agency directory: anonymous callers only ever see ``active`` agencies
    # through the public schema. Pending / rejected / suspended / deleted records
    # are never listed here; admins use ``GET /agencies/admin/`` instead.
    return (
        db.query(models.Agency)
        .filter(func.lower(func.trim(models.Agency.status)) == models.AgencyStatus.ACTIVE.value)
        .offset(skip)
        .limit(limit)
        .all()
    )

@router.get("/count", response_model=dict)
def count_agencies(user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db)):
    require_admin(user)
    total = db.query(models.Agency).count()
    return {"total": total}

@router.get("/admin/", response_model=List[schemas.Agency])
def admin_list_agencies(
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    # Admin agency directory: explicit admin authorization, every canonical status,
    # full administrative schema (includes tax_vat_info / subscription_status /
    # custom_trip_requests_enabled).
    require_admin(user)
    return db.query(models.Agency).offset(skip).limit(limit).all()

@router.get("/admin/{agency_id}", response_model=schemas.Agency)
def admin_get_agency(
    agency_id: int,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    # Admin agency detail: any canonical status, full administrative schema.
    require_admin(user)
    agency = db.query(models.Agency).filter(models.Agency.id == agency_id).first()
    if not agency:
        raise HTTPException(status_code=404, detail="Agency not found")
    return agency

@router.get("/me", response_model=schemas.Agency)
def get_my_agency(
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    # An agency's own record, at any status, with the full self-service schema so
    # onboarding / profile editing keeps working for pending and suspended agencies.
    if _role_value(user) != "agency" or not user.agency_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    agency = db.query(models.Agency).filter(models.Agency.id == user.agency_id).first()
    if not agency:
        raise HTTPException(status_code=404, detail="Agency not found")
    return agency

@router.post("/", response_model=schemas.Agency)
def create_agency(
    agency: schemas.AgencyCreate,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    require_admin(user)
    db_agency = models.Agency(**agency.model_dump())
    db.add(db_agency)
    db.commit()
    db.refresh(db_agency)
    return db_agency

@router.post("/apply", response_model=schemas.AgencyApplication)
def apply_as_agency(
    agency_name: str = Form(...),
    company_email: str = Form(...),
    phone_number: str = Form(...),
    country: str = Form(...),
    office_address: str = Form(...),
    tax_vat_info: str = Form(...),
    password: str = Form(...),
    website: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    business_license: Optional[UploadFile] = File(None),
    tourism_certificate: Optional[UploadFile] = File(None),
    id_verification: Optional[UploadFile] = File(None),
    db: Session = Depends(database.get_db),
):
    email = (company_email or "").strip().lower()
    existing_user = db.query(models.User).filter(models.User.email == email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    normalized_phone = _normalize_phone(phone_number)
    existing_phone = db.query(models.User).filter(models.User.phone_number == normalized_phone).first()
    if existing_phone:
        raise HTTPException(status_code=400, detail="Phone number already registered")

    existing_agency = db.query(models.Agency).filter(models.Agency.name == agency_name).first()
    if existing_agency:
        raise HTTPException(status_code=400, detail="Agency name already exists")

    try:
        auth.validate_strong_password(password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Validate the uploaded documents before creating any account so a rejected file cannot
    # leave a half-registered agency behind.
    uploads = {
        "business_license": business_license,
        "tourism_certificate": tourism_certificate,
        "id_verification": id_verification,
    }
    validated_uploads: dict[str, tuple[str, str]] = {}
    for upload_kind, upload_file in uploads.items():
        if upload_file and upload_file.filename:
            validated_uploads[upload_kind] = _validate_application_upload(upload_file, field=upload_kind)

    hashed_password = auth.get_password_hash(password)
    now = datetime.now(timezone.utc)
    email_code = auth.generate_otp_code(6)
    email_link_token = _generate_email_link_token()
    phone_code = auth.generate_otp_code(6)
    expires_minutes = max(1, OTP_EXPIRE_MINUTES)
    verification_link_expires_at = now + timedelta(hours=max(1, EMAIL_VERIFICATION_LINK_EXPIRE_HOURS))
    new_user = models.User(
        email=email,
        full_name=agency_name,
        hashed_password=hashed_password,
        role=models.UserRole.AGENCY,
        phone_number=normalized_phone,
        country=country,
        is_verified=False,
        is_email_verified=False,
        is_phone_verified=False,
        onboarding_completed=True,
        verification_code=None,
        verification_code_hash=auth.get_password_hash(email_code),
        verification_expires_at=now + timedelta(minutes=expires_minutes),
        email_verification_token_hash=auth.get_password_hash(email_link_token),
        email_verification_token_expires_at=verification_link_expires_at,
        verification_sent_at=now,
        verification_rate_window_start=now,
        verification_rate_count=1,
        phone_verification_code_hash=auth.get_password_hash(phone_code),
        phone_verification_expires_at=now + timedelta(minutes=expires_minutes),
        phone_verification_sent_at=now,
        phone_verification_rate_window_start=now,
        phone_verification_rate_count=1,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    lang = (language or "").strip().lower()
    if lang not in ("en", "ru", "az", "tr"):
        lang = "en"
    verify_link = _build_frontend_url("/auth/email-action", {"mode": "verify-email", "token": email_link_token})
    if lang == "ru":
        subject = "Подтверждение email — TourPie"
        body_text = f"Ваш код подтверждения: {email_code}\nСрок действия кода: {expires_minutes} мин.\nПодтвердить instantly: {verify_link}"
    elif lang == "az":
        subject = "Email təsdiqi — TourPie"
        body_text = f"Təsdiq kodunuz: {email_code}\nKodun etibarlılıq müddəti: {expires_minutes} dəq.\nDərhal təsdiqlə: {verify_link}"
    elif lang == "tr":
        subject = "E‑posta doğrulama — TourPie"
        body_text = f"Doğrulama kodunuz: {email_code}\nKodun geçerlilik süresi: {expires_minutes} dk.\nHemen doğrula: {verify_link}"
    else:
        subject = "Verify your email — TourPie"
        body_text = f"Your verification code: {email_code}\nCode expires in: {expires_minutes} minutes.\nVerify instantly: {verify_link}"
    try:
        meta = auth.send_email_with_meta(email, subject, body_text)
        _record_delivery(db, new_user.id, "email", "register_verify_email", email, "sent", meta.get("provider"))
    except Exception as e:
        logging.getLogger(__name__).exception("Email send failed: %s", str(e))
        _record_delivery(db, new_user.id, "email", "register_verify_email", email, "failed", None, str(e))
        raise HTTPException(status_code=503, detail="Email service is unavailable")

    try:
        auth.send_sms(normalized_phone, _phone_verification_sms(lang, phone_code, expires_minutes))
    except Exception as e:
        logging.getLogger(__name__).exception("SMS send failed: %s", str(e))
        _record_delivery(db, new_user.id, "sms", "register_verify_phone", normalized_phone, "failed", None, str(e))
        raise HTTPException(status_code=503, detail="SMS service is unavailable")
    _record_delivery(db, new_user.id, "sms", "register_verify_phone", normalized_phone, "sent", "twilio" if getattr(auth, "TWILIO_ACCOUNT_SID", None) else "debug")

    agency = models.Agency(
        name=agency_name,
        description=None,
        website=website,
        contact_email=company_email,
        phone_number=phone_number,
        country=country,
        office_address=office_address,
        tax_vat_info=tax_vat_info,
        status=models.AgencyStatus.PENDING.value,
    )
    db.add(agency)
    db.commit()
    db.refresh(agency)

    new_user.agency_id = agency.id
    db.commit()
    db.refresh(new_user)

    app_row = models.AgencyApplication(
        user_id=new_user.id,
        agency_id=agency.id,
        agency_name=agency_name,
        company_email=company_email,
        phone_number=phone_number,
        country=country,
        office_address=office_address,
        website=website,
        tax_vat_info=tax_vat_info,
        status=models.AgencyApplicationStatus.PENDING,
    )
    db.add(app_row)
    db.commit()
    db.refresh(app_row)

    base_dir = (UPLOAD_STORAGE_ROOT / "agency_applications" / str(app_row.id)).resolve()
    base_dir.mkdir(parents=True, exist_ok=True)

    def save_file(kind: str, up: Optional[UploadFile]) -> Optional[str]:
        if not up or not up.filename:
            return None
        validated = validated_uploads.get(kind)
        if not validated:
            return None
        _, safe_name = validated
        dest = (base_dir / f"{kind}_{safe_name}").resolve()
        if dest.parent != base_dir:
            raise HTTPException(status_code=400, detail=f"Invalid file name for {kind}")
        _write_upload_stream(up, dest)
        return dest.relative_to(UPLOAD_DIR_ROOT).as_posix()

    app_row.business_license_path = save_file("business_license", business_license)
    app_row.tourism_certificate_path = save_file("tourism_certificate", tourism_certificate)
    app_row.id_verification_path = save_file("id_verification", id_verification)
    db.commit()
    db.refresh(app_row)
    return app_row

@router.get("/applications", response_model=List[schemas.AgencyApplication])
def list_agency_applications(
    status_filter: Optional[models.AgencyApplicationStatus] = None,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    require_admin(user)
    query = db.query(models.AgencyApplication).order_by(models.AgencyApplication.submitted_at.desc())
    if status_filter:
        query = query.filter(models.AgencyApplication.status == status_filter)
    return query.all()

@router.post("/applications/{application_id}/approve", response_model=schemas.AgencyApplication)
def approve_agency_application(
    application_id: int,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    require_admin(user)
    app_row = db.query(models.AgencyApplication).filter(models.AgencyApplication.id == application_id).first()
    if not app_row:
        raise HTTPException(status_code=404, detail="Application not found")
    if app_row.status == models.AgencyApplicationStatus.APPROVED:
        return app_row

    app_row.status = models.AgencyApplicationStatus.APPROVED
    app_row.rejection_reason = None
    app_row.reviewed_at = datetime.now(timezone.utc)
    app_row.reviewed_by_user_id = user.id

    if app_row.agency_id:
        agency = db.query(models.Agency).filter(models.Agency.id == app_row.agency_id).first()
        if agency:
            agency.status = models.AgencyStatus.ACTIVE.value

    agency_user = db.query(models.User).filter(models.User.id == app_row.user_id).first()
    if agency_user and app_row.agency_id:
        agency_user.agency_id = app_row.agency_id
        agency_user.role = models.UserRole.AGENCY

    db.commit()
    db.refresh(app_row)
    return app_row

@router.post("/applications/{application_id}/reject", response_model=schemas.AgencyApplication)
def reject_agency_application(
    application_id: int,
    reason: Optional[str] = Form(None),
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    require_admin(user)
    app_row = db.query(models.AgencyApplication).filter(models.AgencyApplication.id == application_id).first()
    if not app_row:
        raise HTTPException(status_code=404, detail="Application not found")

    app_row.status = models.AgencyApplicationStatus.REJECTED
    app_row.rejection_reason = reason
    app_row.reviewed_at = datetime.now(timezone.utc)
    app_row.reviewed_by_user_id = user.id
    if app_row.agency_id:
        agency = db.query(models.Agency).filter(models.Agency.id == app_row.agency_id).first()
        if agency:
            agency.status = models.AgencyStatus.REJECTED.value

    db.commit()
    db.refresh(app_row)
    return app_row

@router.get("/applications/{application_id}/documents/{kind}")
def download_agency_application_document(
    application_id: int,
    kind: str,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    app_row = db.query(models.AgencyApplication).filter(models.AgencyApplication.id == application_id).first()
    if not app_row:
        raise HTTPException(status_code=404, detail="Application not found")

    is_admin = _role_value(user) == "admin"
    if not is_admin and app_row.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")

    path_map = {
        "business_license": app_row.business_license_path,
        "tourism_certificate": app_row.tourism_certificate_path,
        "id_verification": app_row.id_verification_path,
    }
    rel_path = path_map.get(kind)
    if not rel_path:
        raise HTTPException(status_code=404, detail="Document not found")

    abs_path = (UPLOAD_DIR_ROOT / rel_path).resolve()
    # Stored paths are generated internally, but never serve anything outside the uploads root.
    if UPLOAD_STORAGE_ROOT.resolve() not in abs_path.parents:
        raise HTTPException(status_code=404, detail="Document not found")
    if not abs_path.is_file():
        raise HTTPException(status_code=404, detail="Document not found")

    return FileResponse(str(abs_path), media_type=_document_media_type(abs_path))

@router.get("/{agency_id}", response_model=schemas.AgencyPublic)
def get_agency(agency_id: int, db: Session = Depends(database.get_db)):
    # Public agency detail: only ``active`` agencies, public schema. Any other
    # status (pending / rejected / suspended / deleted) is indistinguishable from a
    # non-existent agency and returns 404 so callers cannot enumerate them.
    agency = (
        db.query(models.Agency)
        .filter(models.Agency.id == agency_id)
        .filter(func.lower(func.trim(models.Agency.status)) == models.AgencyStatus.ACTIVE.value)
        .first()
    )
    if not agency:
        raise HTTPException(status_code=404, detail="Agency not found")
    return agency

@router.put("/{agency_id}", response_model=schemas.Agency)
def update_agency(
    agency_id: int,
    body: schemas.AgencyUpdate,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    # Ownership / explicit admin authorization: an admin may target any agency, an
    # agency user only its own (a path/agency mismatch is refused). This also covers
    # the pending-agency case so onboarding profile edits stay available.
    require_agency_or_admin(user, agency_id)

    provided = body.model_dump(exclude_unset=True)

    if _role_value(user) == "admin":
        # Admin: apply only the explicitly enumerated administrative fields (no
        # arbitrary model-field mass assignment).
        data = schemas.AgencyAdminUpdate(**provided).model_dump(exclude_unset=True)
    else:
        # Agency: privileged / system-managed fields must never be writable. Reject
        # the request explicitly instead of silently ignoring the change.
        forbidden = sorted(set(provided) - set(schemas.AgencySelfUpdate.model_fields))
        if forbidden:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Not allowed to modify: {', '.join(forbidden)}",
            )
        data = schemas.AgencySelfUpdate(**provided).model_dump(exclude_unset=True)

    agency = db.query(models.Agency).filter(models.Agency.id == agency_id).first()
    if not agency:
        raise HTTPException(status_code=404, detail="Agency not found")

    # A status change must follow the explicit lifecycle policy; every other move is
    # refused (``deleted`` is terminal, ``rejected -> active`` and ``active -> pending``
    # are not permitted). Validating before any mutation keeps a rejected request from
    # partially modifying the agency.
    if "status" in data:
        current_status = _normalize_agency_status(getattr(agency, "status", None))
        target_status = _normalize_agency_status(data["status"])
        if (current_status, target_status) not in _ALLOWED_AGENCY_STATUS_TRANSITIONS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid agency status transition: {current_status or 'unknown'} -> {target_status}",
            )

    for k, v in data.items():
        setattr(agency, k, v)
    db.commit()
    db.refresh(agency)
    return agency

@router.delete("/{agency_id}", response_model=dict)
def delete_agency(
    agency_id: int,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    require_admin(user)
    agency = db.query(models.Agency).filter(models.Agency.id == agency_id).first()
    if not agency:
        raise HTTPException(status_code=404, detail="Agency not found")

    now = datetime.now(timezone.utc)
    users = db.query(models.User).filter(models.User.agency_id == agency_id).all()
    for u in users:
        u.agency_id = None
        u.role = models.UserRole.USER
        u.is_banned = True
        u.banned_until = None
        u.banned_reason = "agency_deleted"

    packages = db.query(models.Package).filter(models.Package.agency_id == agency_id).all()
    for p in packages:
        p.status = "archived"
        p.archived_at = now
        p.updated_at = now

    agency.status = models.AgencyStatus.DELETED.value
    agency.name = f"deleted_agency_{agency_id}"
    agency.description = None
    agency.website = None
    agency.contact_email = None
    agency.phone_number = None
    agency.country = None
    agency.office_address = None
    agency.tax_vat_info = None
    db.commit()
    return {"message": "deleted"}

def _agency_package_count(db: Session, agency_id: int) -> int:
    """Count an agency's packages in SQL without loading the relationship."""
    return int(
        db.query(func.count(models.Package.id))
        .filter(models.Package.agency_id == agency_id)
        .scalar()
        or 0
    )


@router.get("/{agency_id}/stats")
def get_agency_stats(
    agency_id: int,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    agency = _resolve_operational_agency(db, user, agency_id)
    if agency is None:
        agency = db.query(models.Agency).filter(models.Agency.id == agency_id).first()
        if not agency:
            raise HTTPException(status_code=404, detail="Agency not found")

    # Aggregate in SQL: one package COUNT plus one Booking aggregate query.
    # ``active`` mirrors the previous case-sensitive ``status != "cancelled"`` check
    # where a NULL status counted as active, hence the explicit IS NULL branch.
    total_packages = _agency_package_count(db, agency_id)
    active_filter = or_(
        models.Booking.status.is_(None),
        models.Booking.status != models.BookingStatus.CANCELLED.value,
    )
    active_bookings, total_revenue = (
        db.query(
            func.count(case((active_filter, 1), else_=None)),
            func.coalesce(func.sum(models.Booking.total_price), 0.0),
        )
        .join(models.Package, models.Booking.package_id == models.Package.id)
        .filter(models.Package.agency_id == agency_id)
        .one()
    )

    return {
        "total_packages": total_packages,
        "active_bookings": int(active_bookings or 0),
        "total_revenue": float(total_revenue or 0.0),
    }

@router.get("/{agency_id}/availability", response_model=List[schemas.AgencyAvailability])
def list_availability(
    agency_id: int,
    start: Optional[str] = None,
    end: Optional[str] = None,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    _resolve_operational_agency(db, user, agency_id)
    start_date = date.fromisoformat(start) if start else _today_utc()
    end_date = date.fromisoformat(end) if end else date.fromisoformat((_today_utc()).isoformat())
    if end is None:
        end_date = date.fromordinal(start_date.toordinal() + 60)
    rows = (
        db.query(models.AgencyAvailability)
        .filter(models.AgencyAvailability.agency_id == agency_id)
        .filter(models.AgencyAvailability.date >= start_date)
        .filter(models.AgencyAvailability.date <= end_date)
        .order_by(models.AgencyAvailability.date.asc())
        .all()
    )
    return rows

@router.post("/{agency_id}/availability", response_model=schemas.AgencyAvailability)
def upsert_availability(
    agency_id: int,
    body: schemas.AgencyAvailabilityUpsertRequest,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    _resolve_operational_agency(db, user, agency_id)
    try:
        d = date.fromisoformat(body.date)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid date")
    row = (
        db.query(models.AgencyAvailability)
        .filter(models.AgencyAvailability.agency_id == agency_id)
        .filter(models.AgencyAvailability.date == d)
        .first()
    )
    if not row:
        row = models.AgencyAvailability(agency_id=agency_id, date=d)
        db.add(row)
    if body.is_blocked is not None:
        row.is_blocked = bool(body.is_blocked)
    row.capacity_override = body.capacity_override
    db.commit()
    db.refresh(row)
    return row

@router.delete("/{agency_id}/availability/{date_str}")
def delete_availability(
    agency_id: int,
    date_str: str,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    _resolve_operational_agency(db, user, agency_id)
    try:
        d = date.fromisoformat(date_str)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid date")
    row = (
        db.query(models.AgencyAvailability)
        .filter(models.AgencyAvailability.agency_id == agency_id)
        .filter(models.AgencyAvailability.date == d)
        .first()
    )
    if not row:
        return {"message": "Not found"}
    db.delete(row)
    db.commit()
    return {"message": "Deleted"}

@router.get("/{agency_id}/customers", response_model=List[schemas.AgencyCustomerSummary])
def list_customers(
    agency_id: int,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    _resolve_operational_agency(db, user, agency_id)
    rows = (
        db.query(
            models.User.id.label("user_id"),
            models.User.full_name.label("full_name"),
            models.User.email.label("email"),
            func.count(models.Booking.id).label("bookings_count"),
            func.coalesce(func.sum(models.Booking.total_price), 0).label("total_spent"),
        )
        .join(models.Booking, models.Booking.user_id == models.User.id)
        .join(models.Package, models.Booking.package_id == models.Package.id)
        .filter(models.Package.agency_id == agency_id)
        .group_by(models.User.id)
        .order_by(func.count(models.Booking.id).desc())
        .all()
    )
    return [
        schemas.AgencyCustomerSummary(
            user_id=r.user_id,
            full_name=r.full_name,
            # An anonymized (deleted) account keeps its row so the operational
            # figures stay intact, but its synthetic deleted-account email must
            # not leak to the agency: it is reported as ``None``. Normal
            # customers are returned unchanged.
            email=None if is_anonymized_user(r) else r.email,
            bookings_count=int(r.bookings_count or 0),
            total_spent=float(r.total_spent or 0),
        )
        for r in rows
    ]

@router.get("/{agency_id}/analytics", response_model=schemas.AgencyAnalytics)
def get_analytics(
    agency_id: int,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    agency = _resolve_operational_agency(db, user, agency_id)
    if agency is None:
        agency = db.query(models.Agency).filter(models.Agency.id == agency_id).first()
        if not agency:
            raise HTTPException(status_code=404, detail="Agency not found")
    # Count packages in SQL instead of loading the relationship; the empty-package
    # guard below preserves the previous behaviour of skipping the Booking query.
    total_packages = _agency_package_count(db, agency_id)

    counts = {s.value: 0 for s in models.BookingStatus}
    revenue_total = 0.0
    bookings_total = 0
    if total_packages:
        # Group by the normalized status in SQL. Unknown statuses form their own
        # group (still counted in ``bookings_total``) but are never surfaced as
        # response fields. Revenue uses only the three revenue-bearing statuses and
        # COALESCE(offered_total_price, COALESCE(total_price, 0)) so a non-NULL
        # offered price of zero stays zero.
        status_key = func.lower(func.coalesce(models.Booking.status, ""))
        revenue_statuses = (
            models.BookingStatus.CONFIRMED.value,
            models.BookingStatus.COMPLETED.value,
            models.BookingStatus.IN_PROGRESS.value,
        )
        revenue_value = func.coalesce(
            models.Booking.offered_total_price,
            func.coalesce(models.Booking.total_price, 0),
        )
        rows = (
            db.query(
                status_key.label("status_key"),
                func.count(models.Booking.id).label("cnt"),
                func.coalesce(
                    func.sum(case((status_key.in_(revenue_statuses), revenue_value), else_=0)),
                    0,
                ).label("revenue"),
            )
            .join(models.Package, models.Booking.package_id == models.Package.id)
            .filter(models.Package.agency_id == agency_id)
            .group_by(status_key)
            .all()
        )
        for r in rows:
            count = int(r.cnt or 0)
            counts[r.status_key] = counts.get(r.status_key, 0) + count
            bookings_total += count
            revenue_total += float(r.revenue or 0)

    return schemas.AgencyAnalytics(
        total_packages=total_packages,
        bookings_total=bookings_total,
        bookings_pending=counts.get(models.BookingStatus.PENDING.value, 0),
        bookings_payment_pending=counts.get(models.BookingStatus.PAYMENT_PENDING.value, 0),
        bookings_confirmed=counts.get(models.BookingStatus.CONFIRMED.value, 0),
        bookings_in_progress=counts.get(models.BookingStatus.IN_PROGRESS.value, 0),
        bookings_completed=counts.get(models.BookingStatus.COMPLETED.value, 0),
        revenue_total=revenue_total,
    )

@router.get("/{agency_id}/reviews", response_model=List[schemas.AgencyReviewItem])
def list_agency_reviews(
    agency_id: int,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    _resolve_operational_agency(db, user, agency_id)
    reviews = (
        db.query(models.Review)
        .join(models.Package, models.Review.package_id == models.Package.id)
        .filter(models.Package.agency_id == agency_id)
        .order_by(models.Review.created_at.desc())
        .all()
    )
    if not reviews:
        return []

    # The base query uses an inner join on Package, so every review has a
    # package_id; user_id may be NULL. Fetch the related rows in two batched
    # queries instead of two queries per review, then build lookup dictionaries.
    package_ids = {r.package_id for r in reviews if r.package_id is not None}
    user_ids = {r.user_id for r in reviews if r.user_id is not None}
    packages = {
        p.id: p
        for p in db.query(models.Package).filter(models.Package.id.in_(package_ids)).all()
    }
    users = {
        u.id: u
        for u in db.query(models.User).filter(models.User.id.in_(user_ids)).all()
    }

    output: List[schemas.AgencyReviewItem] = []
    for r in reviews:
        pkg = packages.get(r.package_id)
        u = users.get(r.user_id)
        output.append(
            schemas.AgencyReviewItem(
                id=r.id,
                package_id=r.package_id,
                package_title=pkg.title if pkg else str(r.package_id),
                rating=r.rating,
                comment=r.comment,
                created_at=r.created_at,
                user=schemas.UserPublic(id=u.id, full_name=u.full_name) if u else None,
            )
        )
    return output

@router.get("/{agency_id}/team", response_model=List[schemas.AgencyTeamMember])
def list_team(
    agency_id: int,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    _resolve_operational_agency(db, user, agency_id)
    return (
        db.query(models.AgencyTeamMember)
        .filter(models.AgencyTeamMember.agency_id == agency_id)
        .order_by(models.AgencyTeamMember.created_at.desc())
        .all()
    )

@router.post("/{agency_id}/team", response_model=schemas.AgencyTeamMember)
def add_team_member(
    agency_id: int,
    body: schemas.AgencyTeamMemberCreateRequest,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    _resolve_operational_agency(db, user, agency_id)
    email = body.email.strip().lower()
    existing = (
        db.query(models.AgencyTeamMember)
        .filter(models.AgencyTeamMember.agency_id == agency_id)
        .filter(models.AgencyTeamMember.email == email)
        .first()
    )
    if existing:
        return existing
    member = models.AgencyTeamMember(
        agency_id=agency_id,
        email=email,
        full_name=body.full_name,
        role=(body.role or "staff"),
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    return member

@router.delete("/{agency_id}/team/{member_id}")
def remove_team_member(
    agency_id: int,
    member_id: int,
    db: Session = Depends(database.get_db),
    user: models.User = Depends(get_current_user),
):
    _resolve_operational_agency(db, user, agency_id)
    member = db.query(models.AgencyTeamMember).filter(models.AgencyTeamMember.id == member_id).first()
    if not member or member.agency_id != agency_id:
        raise HTTPException(status_code=404, detail="Member not found")
    db.delete(member)
    db.commit()
    return {"message": "Removed"}
