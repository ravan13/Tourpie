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
