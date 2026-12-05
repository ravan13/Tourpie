from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from sqlalchemy import func
import datetime

from . import auth, database, models
from .privacy import is_anonymized_user
from .utils import as_utc

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="users/login")
oauth2_optional = OAuth2PasswordBearer(tokenUrl="users/login", auto_error=False)

def _role_value(user) -> str:
    """Return the user's role as a normalized string.

    Accepts both enum members (e.g. ``models.UserRole.AGENCY``) and plain
    strings, and returns an empty string when no role is present.
    """
    role = getattr(user, "role", None)
    value = getattr(role, "value", role)
    if value is None:
        return ""
    return str(value).strip().lower()

def _normalize_agency_status(value) -> str:
    """Normalize an agency status value to a lowercase string.

    Handles enum members and plain strings transparently, and returns an empty
    string for ``None`` or blank input. This is a pure vocabulary helper only;
    it performs no validation against a fixed set of allowed values.
    """
    if value is None:
        return ""
    normalized = getattr(value, "value", value)
    if normalized is None:
        return ""
    return str(normalized).strip().lower()

def _user_owns_agency(user, agency) -> bool:
    """Whether ``agency`` is the agency linked to ``user``.

    Ownership is defined by the ``users.agency_id`` foreign key: the agency is
    owned by the user when its id matches the user's ``agency_id``. Returns
    ``False`` for a missing agency, a missing user agency link, or a mismatch.
    """
    user_agency_id = getattr(user, "agency_id", None)
    if user_agency_id is None or agency is None:
        return False
    agency_id = getattr(agency, "id", None)
    if agency_id is None:
        return False
    return agency_id == user_agency_id


def _load_user_from_payload(payload: dict, db: Session) -> models.User:
    """Hardened resolution shared by required and optional authentication.

    Validates the account, the session id (`sid`) against the stored session, the
    session revocation/expiry state and the ban status. Raises HTTPException when
    any check fails.
    """
    sub = str(payload["sub"]).strip().lower()
    user = db.query(models.User).filter(func.lower(models.User.email) == sub).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    session_id = str(payload.get("sid") or "").strip()
    if session_id:
        session = (
            db.query(models.UserSession)
            .filter(
                models.UserSession.user_id == user.id,
                models.UserSession.session_id == session_id,
                models.UserSession.revoked_at.is_(None),
            )
            .first()
        )
        if not session:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        expires_at = getattr(session, "expires_at", None)
        if expires_at:
            expires_at = as_utc(expires_at)
            if datetime.datetime.now(datetime.timezone.utc) > expires_at:
                session.revoked_at = datetime.datetime.now(datetime.timezone.utc)
                db.commit()
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    # An anonymized (deleted) account is permanently closed and can never resolve
    # to an authenticated user, independently of its ban fields.
    if is_anonymized_user(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is closed")
    if getattr(user, "is_banned", False):
        banned_until = getattr(user, "banned_until", None)
        if not banned_until:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account restricted")
        banned_until = as_utc(banned_until)
        if datetime.datetime.now(datetime.timezone.utc) < banned_until:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account restricted")
    return user

def get_current_user(
    request: Request,
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(database.get_db),
) -> models.User:
    payload = auth.decode_access_token(token)
    if not payload or not payload.get("sub"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    return _load_user_from_payload(payload, db)

def get_optional_user(token: str | None = Depends(oauth2_optional), db: Session = Depends(database.get_db)) -> models.User | None:
    """Optional authentication for public endpoints.

    The user is returned only when the JWT signature/expiry, the session id, the
    session revocation/expiry state and the ban status are all valid. Anonymous
    requests, and requests carrying an invalid, expired or revoked token (or a banned
    account), resolve to None so public endpoints remain anonymously usable.
    """
    if not token:
        return None
    payload = auth.decode_access_token(token)
    if not payload or not payload.get("sub"):
        return None
    try:
        return _load_user_from_payload(payload, db)
    except HTTPException:
        return None

def get_token_payload(token: str = Depends(oauth2_scheme)) -> dict:
    payload = auth.decode_access_token(token)
    if not payload or not payload.get("sub"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    return payload

def require_roles(*roles: str):
    def _dep(payload: dict = Depends(get_token_payload)) -> dict:
        role = payload.get("role")
        if role not in roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
        return payload
    return _dep

def require_approved_agency(
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
) -> models.Agency:
    """Resolve the current user's own *approved* (``active``) Agency.

    This dependency is strictly agency-only: it deliberately does **not** grant
    admins access, so an admin (or any non-agency caller) is rejected rather than
    silently allowed. Admin-or-agency flows must use their own explicit
    dependency instead of this one.

    The caller is rejected with HTTP 403 unless every one of these holds:

    * the user holds the ``agency`` role;
    * the user is linked to an agency (``user.agency_id`` is set);
    * that agency exists and belongs to the user;
    * the agency status normalizes to the canonical ``active`` value.

    Every failure returns the same generic detail so a caller cannot probe for
    the existence of other agencies. The function always returns an ``Agency``
    and never ``None``; it raises instead.
    """
    if _role_value(user) != models.UserRole.AGENCY.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")

    user_agency_id = getattr(user, "agency_id", None)
    if user_agency_id is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")

    agency = db.query(models.Agency).filter(models.Agency.id == user_agency_id).first()
    if not _user_owns_agency(user, agency):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")

    if _normalize_agency_status(getattr(agency, "status", None)) != models.AgencyStatus.ACTIVE.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency is not active")

    return agency
