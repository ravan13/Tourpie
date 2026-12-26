from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import and_, func, or_, text
from sqlalchemy.exc import IntegrityError
from typing import List, Optional
import datetime
import json
import os
import re
import threading
import time
from urllib.parse import urlparse
from .. import models, schemas, database
from ..deps import get_current_user, get_optional_user, require_approved_agency, _role_value
from ..privacy import is_anonymized_user
from ..services import storage

router = APIRouter()

SUPPORTED_CURRENCIES = {"AZN", "USD", "EUR", "RUB", "TRY"}
USD_RATES = {
    "USD": 1.0,
    "EUR": 0.92,
    "RUB": 92.0,
    "TRY": 32.0,
    "AZN": 1.7,
}

_LINK_RE = re.compile(r"https?://\S+", re.IGNORECASE)

#: Canonical package statuses. ``pending`` and ``rejected`` are moderation states
#: owned by admins; ``expired`` and ``archived`` are lifecycle states.
PACKAGE_STATUSES = {"draft", "pending", "active", "rejected", "archived", "expired"}

#: Statuses an agency may never assign to its own package through the generic
#: status endpoint. Publishing (``active``), the review queue (``pending``), the
#: review outcome (``rejected``) and system-managed expiry are moderation
#: concerns: an agency must go through ``POST /{id}/submit`` and an admin
#: decision instead.
AGENCY_RESTRICTED_STATUSES = {"pending", "active", "rejected", "expired"}

#: Legal status transitions for an agency-owned package. Admins are trusted and
#: keep unrestricted status control; the dedicated moderation endpoints enforce
#: the review transitions (``pending`` -> ``active`` / ``rejected``).
_ALLOWED_STATUS_TRANSITIONS = {
    "draft": {"draft", "pending", "archived"},
    "pending": {"pending", "active", "rejected", "draft"},
    "active": {"active", "draft", "archived", "expired"},
    "rejected": {"rejected", "pending", "draft"},
    "archived": {"archived", "draft", "active"},
    "expired": {"expired", "archived", "draft"},
}

def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _public_review_author(user: Optional[models.User]) -> Optional[schemas.UserPublic]:
    """Sanitize a review author for a public response.

    Read-path only: the author is rendered as a ``UserPublic`` on the response
    object; no stored review or user record is modified. An anonymized author's
    ``full_name`` and ``avatar_url`` are suppressed (the pseudonymous ``id`` is
    preserved), following ``app.privacy.is_anonymized_user``. A missing author
    resolves to ``None`` so existing safe behavior is unchanged.
    """
    if user is None:
        return None
    if is_anonymized_user(user):
        return schemas.UserPublic(id=user.id, full_name=None, avatar_url=None)
    return schemas.UserPublic.model_validate(user)

def _today_utc() -> datetime.date:
    return _now_utc().date()

class InvalidPackageStatus(ValueError):
    """Raised when a value is not one of the canonical ``PACKAGE_STATUSES``."""


def _normalize_status(value) -> str:
    """Return the canonical package status for ``value``.

    ``None``, blank and unrecognized values are *rejected* with
    :class:`InvalidPackageStatus`; they are never silently coerced to ``active``.
    Callers reading a persisted column must use :func:`_stored_status`, which
    tolerates legacy/unknown data instead of raising.
    """
    normalized = getattr(value, "value", value)
    if normalized is None:
        raise InvalidPackageStatus("A package status is required")
    candidate = str(normalized).strip().lower()
    if candidate not in PACKAGE_STATUSES:
        raise InvalidPackageStatus(f"Unrecognized package status: {candidate!r}")
    return candidate


def _stored_status(pkg) -> Optional[str]:
    """Best-effort canonical status of a persisted package.

    Returns ``None`` when the stored value is missing or is not a canonical
    status, so read paths (public visibility, booking eligibility, lifecycle)
    stay fail-closed without raising on legacy data.
    """
    raw = getattr(pkg, "status", None)
    if raw is None:
        return None
    candidate = str(getattr(raw, "value", raw)).strip().lower()
    return candidate if candidate in PACKAGE_STATUSES else None


def _ensure_status_transition(old_status: str, new_status: str) -> None:
    """Reject an illegal agency-owned status transition with HTTP 400."""
    allowed = _ALLOWED_STATUS_TRANSITIONS.get(old_status)
    if allowed is None or new_status not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status transition: {old_status} -> {new_status}",
        )


def _require_admin(user) -> None:
    """Reject any caller that does not hold the ``admin`` role."""
    if _role_value(user) != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required"
        )

def _agency_is_publicly_active(agency) -> bool:
    """True only when an ``Agency`` row exists and is canonically ``active``.

    Only ``Agency.status == "active"`` is exposed to the public. The remaining
    canonical statuses (``pending`` / ``rejected`` / ``suspended`` / ``deleted``)
    and a missing agency row (``None``) are not publicly visible.
    """
    if agency is None:
        return False
    status_value = getattr(agency, "status", None)
    status_value = (status_value or "").strip().lower()
    return status_value == models.AgencyStatus.ACTIVE.value


def _apply_public_agency_scope(query):
    """Restrict a ``Package`` query to packages of canonically ``active`` agencies.

    Public package discovery endpoints must never expose the packages of a
    non-active agency: a suspended agency's packages can keep
    ``Package.status == "active"`` and would otherwise leak into public results.
    The INNER JOIN on the owning agency drops rows with ``agency_id IS NULL``
    (no Agency row), and a single predicate keeps only canonically active
    agencies. The join is part of the existing SELECT, so it adds no statement
    and no N+1.
    """
    return query.join(
        models.Agency, models.Package.agency_id == models.Agency.id
    ).filter(
        func.lower(func.trim(models.Agency.status)) == models.AgencyStatus.ACTIVE.value
    )


def _is_publicly_visible(pkg) -> bool:
    if _stored_status(pkg) != "active":
        return False
    if not _agency_is_publicly_active(getattr(pkg, "agency", None)):
        return False
    today = _today_utc()
    start_date = getattr(pkg, "start_date", None)
    end_date = getattr(pkg, "end_date", None)
    if start_date and isinstance(start_date, datetime.date) and start_date > today:
        return False
    if end_date and isinstance(end_date, datetime.date) and end_date < today:
        return False
    return True

def _log_status_change(
    db: Session,
    package_id: int,
    old_status: str | None,
    new_status: str,
    reason: str | None,
    changed_by_user_id: int | None,
):
    db.add(
        models.PackageStatusLog(
            package_id=package_id,
            old_status=old_status,
            new_status=new_status,
            reason=reason,
            changed_by_user_id=changed_by_user_id,
        )
    )

DEFAULT_LIFECYCLE_THROTTLE_SECONDS = 300.0

# Process-local throttle state for ``_apply_lifecycle_updates`` (C7 Stage 2,
# Layer A). ``time.monotonic`` is exposed as a module attribute so tests can
# inject a fake clock; it keeps the interval immune to wall-clock jumps. The lock
# serialises the pass inside a single process only -- separate worker processes
# keep their own copy of this state and are intentionally NOT coordinated here.
_lifecycle_clock = time.monotonic
_lifecycle_last_run = None
_lifecycle_lock = threading.Lock()

# Stable 64-bit key for the PostgreSQL transaction-level advisory lock that
# coordinates the lifecycle pass across worker *processes* (C7 Stage 2, Layer B).
# A fixed constant means every process contends on the same lock; the lock is
# transaction-scoped, so the database releases it when the transaction ends.
LIFECYCLE_ADVISORY_LOCK_KEY = 8385057620384755968

def _lifecycle_throttle_seconds() -> float:
    """Return the configured lifecycle throttle interval, in seconds.

    Reads ``PACKAGE_LIFECYCLE_THROTTLE_SECONDS`` (default ``300``). ``0``
    disables the time-based throttle while still serialising concurrent runs.
    A missing, blank, non-numeric or negative value falls back to the default so
    a bad configuration can never silently disable the throttle.
    """
    raw = os.getenv("PACKAGE_LIFECYCLE_THROTTLE_SECONDS")
    if raw is None or not raw.strip():
        return DEFAULT_LIFECYCLE_THROTTLE_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_LIFECYCLE_THROTTLE_SECONDS
    if value != value or value < 0:  # NaN or negative -> default
        return DEFAULT_LIFECYCLE_THROTTLE_SECONDS
    return value

def _reset_lifecycle_throttle() -> bool:
    """Test helper: clear the last-attempt timestamp only.

    Thread-safe and never disturbs an in-flight run: it acquires the *production*
    non-blocking lock, so it returns ``False`` without changing anything while a
    lifecycle pass holds the lock. Tests call it before a request that must run
    the pass, keeping results independent of execution order.
    """
    global _lifecycle_last_run
    if not _lifecycle_lock.acquire(blocking=False):
        return False
    try:
        _lifecycle_last_run = None
    finally:
        _lifecycle_lock.release()
    return True

def _run_lifecycle_updates(db: Session):
    today = _today_utc()
    auto_archive_days_raw = os.getenv("AUTO_ARCHIVE_DAYS", "30")
    try:
        auto_archive_days = int(auto_archive_days_raw)
    except Exception:
        auto_archive_days = 30
    if auto_archive_days < 0:
        auto_archive_days = 0

    expiring = (
        db.query(models.Package)
        .filter(models.Package.end_date.isnot(None))
        .filter(models.Package.end_date < today)
        .filter(or_(models.Package.status.is_(None), models.Package.status.notin_(["expired", "archived"])))
        .all()
    )
    changed = False
    for p in expiring:
        old = _stored_status(p) or "active"
        if old != "expired" and old != "archived":
            p.status = "expired"
            p.updated_at = _now_utc()
            _log_status_change(db, p.id, old, "expired", "auto_expired", None)
            changed = True

    if auto_archive_days == 0:
        archive_cutoff = today
    else:
        archive_cutoff = today - datetime.timedelta(days=auto_archive_days)

    to_archive = (
        db.query(models.Package)
        .filter(models.Package.status == "expired")
        .filter(models.Package.end_date.isnot(None))
        .filter(models.Package.end_date <= archive_cutoff)
        .all()
    )
    for p in to_archive:
        old = _stored_status(p) or "active"
        if old != "archived":
            p.status = "archived"
            p.archived_at = _now_utc()
            p.updated_at = _now_utc()
            _log_status_change(db, p.id, old, "archived", "auto_archived", None)
            changed = True

    if changed:
        db.commit()

def _lifecycle_dialect_name(db: Session) -> str | None:
    """Best-effort dialect name for the session's bind, or ``None`` when unknown.

    Real SQLAlchemy sessions always expose ``get_bind()``; the ``None`` fallback
    only covers lightweight session doubles used in tests, which are treated as
    non-PostgreSQL so no PostgreSQL-specific SQL is ever issued for them.
    """
    get_bind = getattr(db, "get_bind", None)
    if get_bind is None:
        return None
    bind = get_bind()
    return getattr(getattr(bind, "dialect", None), "name", None)

def _acquire_lifecycle_advisory_lock(db: Session) -> bool:
    """Try the cross-process PostgreSQL advisory lock for the lifecycle pass.

    Non-PostgreSQL dialects bypass the lock entirely and return ``True`` so the
    existing behaviour is preserved. On PostgreSQL this issues the transaction-
    level ``pg_try_advisory_xact_lock`` and reports whether the lock was granted;
    a ``False`` result means another worker process is already running the pass,
    so the caller skips. The lock is scoped to the session's current transaction
    and released by the database at its end, so no extra commit/rollback/close is
    introduced here.
    """
    if _lifecycle_dialect_name(db) != "postgresql":
        return True
    result = db.execute(
        text("SELECT pg_try_advisory_xact_lock(:lock_key)"),
        {"lock_key": LIFECYCLE_ADVISORY_LOCK_KEY},
    )
    return bool(result.scalar())

def _apply_lifecycle_updates(db: Session):
    """Run the expiry/archive pass at most once per process throttle interval.

    Layer A (process-local, unchanged): a non-blocking threading lock makes the
    interval check and the execute/skip decision atomic inside one process.
    Layer B: on PostgreSQL, after the local gate allows execution, a transaction-
    level advisory lock coordinates the pass across worker processes; if it cannot
    be acquired, execution is skipped immediately. Non-PostgreSQL dialects bypass
    Layer B and keep the previous behaviour.

    Attempt-based: the timestamp is recorded when a pass *starts*, so a no-op run
    still consumes the interval and a failed run is not retried before the
    interval elapses. A run skipped because the advisory lock is held is not an
    attempt, so it does not consume the interval. Exceptions propagate unchanged
    (database errors are never swallowed).
    """
    global _lifecycle_last_run
    if not _lifecycle_lock.acquire(blocking=False):
        # Another thread in this process is already running the pass.
        return
    try:
        interval = _lifecycle_throttle_seconds()
        now = _lifecycle_clock()
        if interval > 0 and _lifecycle_last_run is not None:
            if (now - _lifecycle_last_run) < interval:
                return
        if not _acquire_lifecycle_advisory_lock(db):
            # Another worker process holds the cross-process lock; skip.
            return
        _lifecycle_last_run = now
        _run_lifecycle_updates(db)
    finally:
        _lifecycle_lock.release()

def _detect_violation(text: str) -> str | None:
    v = (text or "").lower()
    banned = [
        "nazi",
        "hitler",
        "kill yourself",
        "kys",
        "faggot",
        "retard",
        "whore",
        "slut",
        "сука",
        "убью",
        "нацист",
        "хуй",
        "пидор",
        "amk",
        "orospu",
        "siktir",
        "aq",
    ]
    for w in banned:
        if w in v:
            return "harmful_language"
    links = _LINK_RE.findall(text or "")
    if len(links) >= 3:
        return "suspicious_links"
    if links and ("verify" in v or "login" in v or "password" in v):
        return "phishing_like_text"
    return None

def _normalize_currency(value: str | None) -> str | None:
    if not value:
        return None
    code = str(value).upper().strip()
    return code if code in SUPPORTED_CURRENCIES else None

def _convert_amount(amount: float, from_currency: str, to_currency: str) -> float:
    if from_currency == to_currency:
        return float(amount)
    from_rate = USD_RATES.get(from_currency, 1.0)
    to_rate = USD_RATES.get(to_currency, 1.0)
    if from_rate == 0:
        return 0.0
    usd = float(amount) / from_rate
    return usd * to_rate

def _safe_number(value) -> float | None:
    try:
        n = float(value)
    except Exception:
        return None
    if not (n == n):  # NaN
        return None
    if n < 0:
        return None
    return n

def _normalize_prices(value) -> dict[str, float] | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return None
    if not isinstance(value, dict):
        return None
    out: dict[str, float] = {}
    for k, v in value.items():
        code = _normalize_currency(k)
        if not code:
            continue
        n = _safe_number(v)
        if n is None:
            continue
        out[code] = float(n)
    return out


def _coerce_string_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        try:
            value = json.loads(raw)
        except Exception:
            # Backward compatibility for legacy plain-text values.
            return [raw]
    if isinstance(value, list):
        return [str(item).strip() for item in value if isinstance(item, str) and str(item).strip()]
    return []


def _serialize_text_list(value) -> str:
    return json.dumps(_coerce_string_list(value))


#: Caps guarding the package included/excluded service lists against abusive payloads.
PACKAGE_SERVICE_ITEMS_MAX = 50
PACKAGE_SERVICE_ITEM_MAX_LENGTH = 200

#: URL schemes that are never acceptable as a package image reference.
_UNSAFE_IMAGE_URL_SCHEMES = {"data", "javascript", "vbscript", "file", "blob", "about"}

#: Storage-key prefix owned by the secure package-image upload policy.
_PACKAGE_IMAGE_KEY_PREFIX = "uploads/packages/"


def _validate_service_items(items: List[str], field: str) -> List[str]:
    """Validate an included/excluded service list, preserving order.

    Rejects payloads that exceed the item-count cap or the per-item length cap so a
    single package cannot be used to store unbounded text.
    """
    if len(items) > PACKAGE_SERVICE_ITEMS_MAX:
        raise HTTPException(status_code=400, detail=f"Too many {field} items")
    for item in items:
        if len(item) > PACKAGE_SERVICE_ITEM_MAX_LENGTH:
            raise HTTPException(status_code=400, detail=f"{field} item is too long")
    return items


def _package_image_storage_key(url: str) -> Optional[str]:
    """Return the ``uploads/packages/<agency_id>/...`` key referenced by ``url``.

    Handles both bare storage keys (local provider without a public base URL) and
    absolute public URLs whose path embeds the package-upload prefix. Returns ``None``
    when the value does not reference a managed package upload.
    """
    marker_index = url.find(_PACKAGE_IMAGE_KEY_PREFIX)
    if marker_index == -1:
        return None
    candidate = url[marker_index:].split("?", 1)[0].split("#", 1)[0]
    try:
        return storage.normalize_key(candidate)
    except storage.InvalidStorageKeyError:
        return None


def _validate_package_image_url(raw, acting_agency: Optional[models.Agency]) -> None:
    """Reject unsafe package image references and cross-agency uploads.

    Only ``http`` / ``https`` URLs and managed relative storage keys are accepted, so
    ``data:``, ``javascript:`` and other unsafe schemes can never be persisted. When the
    reference points at a managed package upload, the owning agency embedded in the key
    must match the acting agency, so one agency cannot attach another agency's uploaded
    image. Admins (``acting_agency`` is ``None``) are exempt from the ownership check.
    """
    if not isinstance(raw, str):
        return
    value = raw.strip()
    if not value:
        return
    if value.lower().startswith("data:"):
        raise HTTPException(status_code=400, detail="Package image data URLs are not allowed")

    scheme = value.split(":", 1)[0].lower() if ":" in value.split("/", 1)[0] else ""
    if scheme:
        if scheme not in ("http", "https"):
            raise HTTPException(status_code=400, detail="Unsafe package image URL")
        if urlparse(value).scheme.lower() not in ("http", "https"):
            raise HTTPException(status_code=400, detail="Unsafe package image URL")
    elif not value.startswith("uploads/"):
        raise HTTPException(status_code=400, detail="Invalid package image URL")

    key = _package_image_storage_key(value)
    if key is not None and acting_agency is not None:
        parts = key.split("/")
        owner_id = parts[2] if len(parts) > 2 else None
        if owner_id != str(acting_agency.id):
            raise HTTPException(status_code=403, detail="Cannot attach another agency's image")


def _validate_package_image_urls(image_url, images, acting_agency: Optional[models.Agency]) -> None:
    """Validate every package image reference (cover image plus gallery)."""
    _validate_package_image_url(image_url, acting_agency)
    if isinstance(images, list):
        for image in images:
            _validate_package_image_url(image, acting_agency)

def _resolve_unit_price(pkg, currency: str | None) -> float:
    requested = _normalize_currency(currency) or _normalize_currency(getattr(pkg, "base_currency", None)) or "USD"
    base_currency = _normalize_currency(getattr(pkg, "base_currency", None)) or "USD"
    base_price = _safe_number(getattr(pkg, "price", 0)) or 0.0
    pricing_mode = getattr(pkg, "pricing_mode", None) or "auto"
    prices = _normalize_prices(getattr(pkg, "prices", None)) or {}
    if pricing_mode == "manual":
        direct = _safe_number(prices.get(requested))
        if direct is not None:
            return float(direct)
        base_manual = _safe_number(prices.get(base_currency))
        if base_manual is not None:
            return float(_convert_amount(base_manual, base_currency, requested))
    return float(_convert_amount(base_price, base_currency, requested))


# --- F8 P5 Strategy 1: conservative raw-price pre-filter -------------------
#
# ``search_packages`` resolves each package's unit price in Python
# (``_resolve_unit_price``) and filters on ``unit * travelers``. That pass stays
# the single source of truth. The helpers below derive *superset* bounds for the
# raw indexed ``Package.price`` column so that SQL can prune rows before they are
# loaded; a row is discarded only when it provably cannot pass the Python filter.
# Manual-priced rows (whose unit price comes from the opaque ``prices`` JSON) and
# non-finite prices are always kept.
_PRICE_PREFILTER_EPSILON = 1e-9


def _rate_bounds() -> tuple[float, float]:
    """Smallest and largest positive USD rate (EUR=0.92, RUB=92.0)."""
    rates = [r for r in USD_RATES.values() if r > 0]
    return min(rates), max(rates)


def _traveler_count(people, adults, children, teenagers, infants) -> int:
    """Total traveler count used by the budget filter (always >= 1).

    Mirrors the historical inline logic exactly: when any explicit passenger
    count is supplied it takes precedence over ``people``; each part is coerced
    with ``int`` (non-numeric -> 0) and only positives are summed.
    """
    parts = [adults, children, teenagers, infants]
    if any(part is not None for part in parts):
        total = 0
        for part in parts:
            if part is None:
                continue
            try:
                value = int(part)
            except Exception:
                value = 0
            if value > 0:
                total += value
        return total if total >= 1 else 1
    count = int(people or 1)
    return count if count >= 1 else 1


def _price_prefilter_bounds(resolved_currency, safe_people, safe_min, safe_max):
    """Return ``(lower, upper)`` raw-``price`` bounds, or ``None`` when unsafe.

    Both sides are *supersets*: any row the Python filter accepts is guaranteed
    to satisfy ``lower <= price <= upper`` (for whichever sides are provided), so
    the SQL pre-filter can never drop an accepted row. ``None`` for a side means
    that bound is not applied.
    """
    if safe_min is None and safe_max is None:
        return None
    people = float(safe_people) if safe_people and safe_people > 0 else 1.0
    lower = None
    upper = None

    if resolved_currency:
        rate = USD_RATES.get(resolved_currency)
        if not rate or rate <= 0:
            return None
        min_rate, max_rate = _rate_bounds()
        # unit = price * rate[requested] / rate[base_currency], where the per-row
        # base rate lies within [min_rate, max_rate]. Hence unit*people is bounded
        # by price * (rate/min_rate) * people ... price * (rate/max_rate) * people.
        if safe_min is not None and safe_min > 0:
            lower = float(safe_min) * min_rate / (rate * people)
        if safe_max is not None:
            upper = float(safe_max) * max_rate / (rate * people)
    else:
        # No usable currency: the per-row requested currency equals its own base
        # currency, so the conversion is the identity and unit == base price.
        if safe_min is not None and safe_min > 0:
            lower = float(safe_min) / people
        if safe_max is not None:
            upper = float(safe_max) / people

    if lower is None and upper is None:
        return None
    if lower is not None:
        lower *= 1.0 - _PRICE_PREFILTER_EPSILON
    if upper is not None:
        upper *= 1.0 + _PRICE_PREFILTER_EPSILON
    return lower, upper


def _price_prefilter_condition(lower, upper):
    """SQL predicate keeping every row the Python price filter could accept."""
    price = models.Package.price
    base = func.coalesce(price, 0.0)
    terms = [
        # Manual rows resolve through the opaque ``prices`` JSON -> never prune.
        models.Package.pricing_mode == "manual",
        # Non-finite guard: PostgreSQL float8 sorts NaN above every value, so a
        # bare range test would wrongly prune NaN (and the bounds exclude
        # +Infinity / -Infinity). ``price - price`` is NaN for NaN, +Infinity and
        # -Infinity (inf - inf = NaN) but exactly 0 for finite prices, and
        # PostgreSQL evaluates ``NaN != 0`` as true -- so this term keeps every
        # non-finite row.
        (price - price) != 0.0,
    ]
    range_terms = []
    if lower is not None:
        range_terms.append(base >= lower)
    if upper is not None:
        range_terms.append(base <= upper)
    terms.append(and_(*range_terms))
    return or_(*terms)


def format_package(pkg):
    pkg.images = _coerce_string_list(getattr(pkg, "images", None))
    pkg.highlights = _coerce_string_list(getattr(pkg, "highlights", None))
    pkg.included_services = _coerce_string_list(getattr(pkg, "included_services", None))
    pkg.excluded_services = _coerce_string_list(getattr(pkg, "excluded_services", None))

    if getattr(pkg, "prices", None) and isinstance(pkg.prices, str):
        try:
            parsed = json.loads(pkg.prices)
            pkg.prices = parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pkg.prices = None

    return pkg


def _resolve_acting_agency(db: Session, user: models.User) -> Optional[models.Agency]:
    """Resolve the agency a package-management operation acts on behalf of.

    Admins keep unrestricted access and resolve to ``None`` so their existing
    behaviour is untouched. An agency user is delegated to the shared
    ``require_approved_agency`` dependency, which accepts only the caller's own
    ``active`` agency: a missing agency link, a missing or mismatched agency, and
    ``pending`` / ``rejected`` / ``suspended`` / ``deleted`` statuses each raise
    the shared HTTP 403. The returned ``Agency`` lets callers validate package
    ownership against the authenticated relationship instead of a client-supplied
    ``agency_id``.
    """
    if _role_value(user) == "admin":
        return None
    return require_approved_agency(user=user, db=db)


# --- Package availability management (Sprint 3.3.3) ------------------------- #
#
# A package owns its own operational availability (``PackageAvailability``),
# separate from agency-wide availability (``AgencyAvailability``). These rows
# drive booking capacity: ``bookings._enforce_booking_capacity`` (Sprint 3.3.4)
# refuses a blocked day and treats a day's ``capacity_override`` as replacing
# the package baseline capacity.

def _parse_availability_date(value) -> datetime.date:
    """Parse an ISO-8601 calendar date, rejecting anything else with HTTP 400."""
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail="Invalid date")
    try:
        return datetime.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid date") from exc


def _validate_capacity_override(value) -> Optional[int]:
    """Validate a per-day capacity override, returning ``None`` for no override."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(status_code=400, detail="Invalid capacity override")
    if value < 0:
        raise HTTPException(status_code=400, detail="Capacity override cannot be negative")
    if value > schemas.PACKAGE_AVAILABILITY_MAX_CAPACITY:
        raise HTTPException(status_code=400, detail="Capacity override is too large")
    return value


def _get_manageable_package(db: Session, package_id: int, user: models.User) -> models.Package:
    """Resolve a package the caller is allowed to manage, or raise 403/404.

    Only the owning *approved* agency (delegated to ``require_approved_agency``)
    or an admin may manage a package's operational data. A non-agency/non-admin
    caller is refused with HTTP 403 ``Agency access required``; an agency acting
    on another agency's package is refused with HTTP 403 ``Not allowed``; and a
    missing package is HTTP 404. Ownership is checked against the authenticated
    relationship, never a client-supplied value.
    """
    role_value = _role_value(user)
    if role_value not in ("agency", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    acting_agency = _resolve_acting_agency(db, user)
    pkg = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    if acting_agency is not None and pkg.agency_id != acting_agency.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")
    return pkg


def _find_availability(db: Session, package_id: int, day: datetime.date):
    return (
        db.query(models.PackageAvailability)
        .filter(models.PackageAvailability.package_id == package_id)
        .filter(models.PackageAvailability.date == day)
        .first()
    )


@router.get("/{package_id}/availability", response_model=List[schemas.PackageAvailability])
def list_package_availability(
    package_id: int,
    start: Optional[str] = None,
    end: Optional[str] = None,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    """List a managed package's per-date availability entries (optionally ranged)."""
    pkg = _get_manageable_package(db, package_id, user)
    query = db.query(models.PackageAvailability).filter(
        models.PackageAvailability.package_id == pkg.id
    )
    if start:
        query = query.filter(models.PackageAvailability.date >= _parse_availability_date(start))
    if end:
        query = query.filter(models.PackageAvailability.date <= _parse_availability_date(end))
    return query.order_by(models.PackageAvailability.date.asc()).all()


@router.put("/{package_id}/availability", response_model=schemas.PackageAvailability)
def upsert_package_availability(
    package_id: int,
    body: schemas.PackageAvailabilityUpsertRequest,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    """Create or update a single package/date availability entry.

    The unique ``(package_id, date)`` index guarantees at most one row per
    package/day, so the write is an upsert: an existing row is updated in place
    and a new one is inserted only when none exists. A concurrent insert that
    loses the race on that unique index is caught and retried as an update.
    """
    pkg = _get_manageable_package(db, package_id, user)
    day = _parse_availability_date(body.date)
    capacity = _validate_capacity_override(body.capacity_override)
    blocked = bool(body.is_blocked) if body.is_blocked is not None else None

    row = _find_availability(db, pkg.id, day)
    if row is None:
        row = models.PackageAvailability(
            package_id=pkg.id,
            date=day,
            is_blocked=blocked if blocked is not None else False,
            capacity_override=capacity,
            created_at=_now_utc(),
            updated_at=_now_utc(),
        )
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            # Lost the unique-index race: fall back to updating the winning row.
            db.rollback()
            row = _find_availability(db, pkg.id, day)
            if row is None:
                raise
            if blocked is not None:
                row.is_blocked = blocked
            row.capacity_override = capacity
            row.updated_at = _now_utc()
            db.commit()
    else:
        if blocked is not None:
            row.is_blocked = blocked
        row.capacity_override = capacity
        row.updated_at = _now_utc()
        db.commit()
    db.refresh(row)
    return row


@router.delete("/{package_id}/availability/{date_str}")
def delete_package_availability(
    package_id: int,
    date_str: str,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    """Delete a single package/date availability entry."""
    pkg = _get_manageable_package(db, package_id, user)
    day = _parse_availability_date(date_str)
    row = _find_availability(db, pkg.id, day)
    if row is None:
        raise HTTPException(status_code=404, detail="Availability entry not found")
    db.delete(row)
    db.commit()
    return {"message": "Deleted"}


@router.get("/{package_id}/moderation", response_model=schemas.PackageModerationInfo)
def get_package_moderation(
    package_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    """Return a managed package's latest moderation outcome (rejection reason).

    Only the owning approved agency or an admin may read this. The latest
    rejection is chosen deterministically by ``created_at`` then ``id`` (both
    descending). The public ``Package`` schema is deliberately untouched, so a
    rejection reason is never exposed through list, search or detail responses.
    """
    pkg = _get_manageable_package(db, package_id, user)
    latest = (
        db.query(models.PackageStatusLog)
        .filter(models.PackageStatusLog.package_id == pkg.id)
        .filter(func.lower(models.PackageStatusLog.new_status) == "rejected")
        .order_by(
            models.PackageStatusLog.created_at.desc(),
            models.PackageStatusLog.id.desc(),
        )
        .first()
    )
    return schemas.PackageModerationInfo(
        package_id=pkg.id,
        status=_stored_status(pkg),
        rejection_reason=latest.reason if latest is not None else None,
        rejected_at=latest.created_at if latest is not None else None,
    )


@router.get("/", response_model=List[schemas.Package])
def get_packages(skip: int = 0, limit: int = 100, db: Session = Depends(database.get_db)):
    _apply_lifecycle_updates(db)
    today = _today_utc()
    packages = (
        _apply_public_agency_scope(
            db.query(models.Package).options(joinedload(models.Package.agency))
        )
        .filter(models.Package.status == "active")
        .filter(or_(models.Package.start_date.is_(None), models.Package.start_date <= today))
        .filter(or_(models.Package.end_date.is_(None), models.Package.end_date >= today))
        .order_by(models.Package.created_at.desc(), models.Package.id.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return [format_package(pkg) for pkg in packages]

@router.get("/count", response_model=dict)
def count_packages(current_user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db)):
    role_value = current_user.role.value if hasattr(current_user.role, "value") else current_user.role
    if role_value != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    total = db.query(models.Package).count()
    return {"total": total}

@router.get("/search", response_model=List[schemas.Package])
def search_packages(
    budget: Optional[float] = None,
    min_budget: Optional[float] = None,
    max_budget: Optional[float] = None,
    people: Optional[int] = 1,
    adults: Optional[int] = None,
    children: Optional[int] = None,
    teenagers: Optional[int] = None,
    infants: Optional[int] = None,
    duration: Optional[int] = None,
    duration_min: Optional[int] = None,
    duration_max: Optional[int] = None,
    destination: Optional[str] = None,
    country: Optional[str] = None,
    city: Optional[str] = None,
    region: Optional[str] = None,
    category: Optional[str] = None,
    package_type: Optional[str] = None,
    hotel_rating_min: Optional[int] = None,
    hotel_rating_max: Optional[int] = None,
    transportation_type: Optional[str] = None,
    currency: Optional[str] = None,
    depart_date: Optional[str] = None,
    return_date: Optional[str] = None,
    flexible_days: Optional[int] = None,
    sort_by: Optional[str] = "best_value", # cheapest, best_value, popular
    skip: Optional[int] = None,
    limit: Optional[int] = None,
    db: Session = Depends(database.get_db)
):
    _apply_lifecycle_updates(db)
    query = _apply_public_agency_scope(
        db.query(models.Package).options(joinedload(models.Package.agency))
    )
    today = _today_utc()
    query = (
        query.filter(models.Package.status == "active")
        .filter(or_(models.Package.start_date.is_(None), models.Package.start_date <= today))
        .filter(or_(models.Package.end_date.is_(None), models.Package.end_date >= today))
    )
    
    if duration_min is not None:
        query = query.filter(models.Package.duration_days >= int(duration_min))
    if duration_max is not None:
        query = query.filter(models.Package.duration_days <= int(duration_max))
    if duration:
        query = query.filter(models.Package.duration_days <= int(duration))

    if destination:
        query = query.filter(models.Package.destination.ilike(f"%{destination}%"))

    if country:
        query = query.filter(models.Package.country.ilike(f"%{country}%"))
    if city:
        query = query.filter(models.Package.city.ilike(f"%{city}%"))
    if region:
        query = query.filter(models.Package.region.ilike(f"%{region}%"))

    if category:
        query = query.filter(models.Package.category.ilike(f"%{category}%"))

    if package_type:
        query = query.filter(models.Package.package_type.ilike(f"%{package_type}%"))
    if transportation_type:
        query = query.filter(models.Package.transportation_type.ilike(f"%{transportation_type}%"))
    if hotel_rating_min is not None:
        query = query.filter(models.Package.hotel_rating.is_not(None)).filter(models.Package.hotel_rating >= int(hotel_rating_min))
    if hotel_rating_max is not None:
        query = query.filter(models.Package.hotel_rating.is_not(None)).filter(models.Package.hotel_rating <= int(hotel_rating_max))
        
    def _parse_date(value: Optional[str]) -> Optional[datetime.date]:
        if not value:
            return None
        try:
            return datetime.date.fromisoformat(value)
        except Exception:
            return None

    depart = _parse_date(depart_date)
    ret = _parse_date(return_date)
    flex = int(flexible_days or 0)
    if flex < 0:
        flex = 0
    if flex > 14:
        flex = 14

    # User-supplied travel-window filtering, pushed into SQL. Each predicate
    # keeps rows whose date column is NULL (matching the previous Python
    # behaviour, which skipped the check when start_date/end_date was missing)
    # and uses inclusive boundaries (<= / >=) to match the old strict-inequality
    # rejections. ``flexible_days`` only widens the depart_date window and is
    # never applied to return_date. Invalid/empty dates parse to None and add no
    # predicate, matching the previous behaviour.
    if depart:
        if flex:
            d1 = depart - datetime.timedelta(days=flex)
            d2 = depart + datetime.timedelta(days=flex)
            query = query.filter(or_(models.Package.start_date.is_(None), models.Package.start_date <= d2))
            query = query.filter(or_(models.Package.end_date.is_(None), models.Package.end_date >= d1))
        else:
            query = query.filter(or_(models.Package.start_date.is_(None), models.Package.start_date <= depart))
            query = query.filter(or_(models.Package.end_date.is_(None), models.Package.end_date >= depart))
    if ret:
        query = query.filter(or_(models.Package.start_date.is_(None), models.Package.start_date <= ret))
        query = query.filter(or_(models.Package.end_date.is_(None), models.Package.end_date >= ret))

    resolved_currency = _normalize_currency(currency)

    effective_max = max_budget if max_budget is not None else budget
    effective_min = min_budget
    safe_max = None
    safe_min = None
    safe_people = 1
    if effective_max is not None or effective_min is not None:
        safe_people = _traveler_count(people, adults, children, teenagers, infants)
        safe_max = _safe_number(effective_max) if effective_max is not None else None
        safe_min = _safe_number(effective_min) if effective_min is not None else None

    # F8 P5 Strategy 1: conservative raw-price pre-filter. The bounds returned by
    # ``_price_prefilter_bounds`` are proven supersets of the Python price filter
    # below, so this can only prune rows the authoritative Python pass would drop.
    bounds = _price_prefilter_bounds(resolved_currency, safe_people, safe_min, safe_max)
    if bounds is not None:
        query = query.filter(_price_prefilter_condition(*bounds))

    packages = query.all()

    if safe_max is not None or safe_min is not None:
        filtered = []
        for p in packages:
            unit = _resolve_unit_price(p, resolved_currency)
            total = unit * safe_people
            if safe_min is not None and total < float(safe_min):
                continue
            if safe_max is not None and total > float(safe_max):
                continue
            filtered.append(p)
        packages = filtered

    # Sorting logic
    if sort_by == "cheapest":
        packages.sort(key=lambda x: _resolve_unit_price(x, resolved_currency))
    elif sort_by == "best_value":
        # Best value = price / duration (cheaper per day)
        packages.sort(
            key=lambda x: _resolve_unit_price(x, resolved_currency) / x.duration_days
            if x.duration_days and x.duration_days > 0
            else _resolve_unit_price(x, resolved_currency)
        )
    elif sort_by == "popular":
        # Count reviews for every result package in a single batched query
        # instead of lazy-loading ``pkg.reviews`` (one SELECT per package).
        # All reviews count, matching the previous ``len(pkg.reviews)`` behavior
        # (hidden reviews included); packages with no reviews score zero.
        review_counts: dict[int, int] = {}
        if packages:
            package_ids = [p.id for p in packages]
            review_counts = dict(
                db.query(models.Review.package_id, func.count(models.Review.id))
                .filter(models.Review.package_id.in_(package_ids))
                .group_by(models.Review.package_id)
                .all()
            )
        packages.sort(key=lambda x: int(review_counts.get(x.id, 0) or 0), reverse=True)

    # Optional pagination. Applied in Python (never SQL LIMIT/OFFSET) after all
    # SQL filters, Python price/date filtering and sorting so the sliced window
    # preserves the exact existing ordering. When both params are omitted the
    # result is unchanged (the five frontend callers get the full set).
    if skip is not None or limit is not None:
        start = int(skip) if skip is not None else 0
        if start < 0:
            start = 0
        end = None
        if limit is not None:
            end = int(limit)
            if end < 0:
                end = 0
            end = start + end
        packages = packages[start:end]

    return [format_package(pkg) for pkg in packages]

@router.get("/{package_id}/reviews", response_model=List[schemas.ReviewWithUser])
def get_package_reviews(package_id: int, db: Session = Depends(database.get_db)):
    package = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not package:
        raise HTTPException(status_code=404, detail="Package not found")
    reviews = (
        db.query(models.Review)
        .options(joinedload(models.Review.user))
        .filter(models.Review.package_id == package_id)
        .filter(models.Review.is_hidden.is_(False))
        .order_by(models.Review.created_at.desc())
        .all()
    )
    return [
        schemas.ReviewWithUser(
            id=review.id,
            package_id=review.package_id,
            rating=review.rating,
            comment=review.comment,
            user_id=review.user_id,
            created_at=review.created_at,
            user=_public_review_author(review.user),
        )
        for review in reviews
    ]

def _apply_review_update(
    db: Session,
    existing: models.Review,
    user: models.User,
    body: schemas.ReviewCreate,
) -> models.Review:
    """Apply ``body`` to an existing review and persist it.

    Shared by the normal upsert path and the concurrency fallback in
    :func:`create_review`, so both apply identical moderation rules: a comment
    that trips the violation detector hides the review and records a
    ``ModerationLog``. The unique constraint on ``(user_id, package_id)`` means
    this path only ever updates, never inserts.
    """
    existing.rating = body.rating
    existing.comment = body.comment
    existing.is_hidden = False
    violation = _detect_violation(existing.comment or "")
    if violation:
        existing.is_hidden = True
        db.add(
            models.ModerationLog(
                entity_type="review",
                entity_id=existing.id,
                user_id=user.id,
                reason=violation,
                action="hidden",
            )
        )
    db.commit()
    db.refresh(existing)
    return existing

@router.post("/{package_id}/reviews", response_model=schemas.ReviewWithUser)
def create_review(
    package_id: int,
    body: schemas.ReviewCreate,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    if body.rating < 1 or body.rating > 5:
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 5")
    package = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not package:
        raise HTTPException(status_code=404, detail="Package not found")

    # Booking eligibility is required for both creating and updating a review.
    # Updating an existing review must not bypass this validation.
    has_booking = (
        db.query(models.Booking)
        .filter(models.Booking.user_id == user.id)
        .filter(models.Booking.package_id == package_id)
        .filter(models.Booking.status.in_([models.BookingStatus.COMPLETED.value, models.BookingStatus.CONFIRMED.value, models.BookingStatus.IN_PROGRESS.value]))
        .first()
        is not None
    )
    if not has_booking:
        raise HTTPException(status_code=403, detail="Booking required to review")

    existing = (
        db.query(models.Review)
        .filter(models.Review.package_id == package_id)
        .filter(models.Review.user_id == user.id)
        .first()
    )
    if existing:
        return _apply_review_update(db, existing, user, body)

    review = models.Review(
        user_id=user.id,
        package_id=package_id,
        rating=body.rating,
        comment=body.comment,
    )
    violation = _detect_violation(review.comment or "")
    if violation:
        review.is_hidden = True
    db.add(review)
    try:
        db.commit()
    except IntegrityError:
        # A concurrent request inserted the same (user_id, package_id) review
        # first, so the unique constraint rejected this row. Roll back and
        # update the row that won the race instead of surfacing the raw
        # database error (or a 500) to the client.
        db.rollback()
        winner = (
            db.query(models.Review)
            .filter(models.Review.package_id == package_id)
            .filter(models.Review.user_id == user.id)
            .first()
        )
        if winner is None:
            raise HTTPException(status_code=409, detail="Review already exists")
        return _apply_review_update(db, winner, user, body)
    db.refresh(review)
    if violation:
        db.add(
            models.ModerationLog(
                entity_type="review",
                entity_id=review.id,
                user_id=user.id,
                reason=violation,
                action="hidden",
            )
        )
        db.commit()
    return review

@router.delete("/{package_id}/reviews/me")
def delete_my_review(
    package_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    review = (
        db.query(models.Review)
        .filter(models.Review.package_id == package_id)
        .filter(models.Review.user_id == user.id)
        .first()
    )
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    db.delete(review)
    db.commit()
    return {"message": "Review deleted"}

@router.get("/reviews/me", response_model=List[schemas.ReviewWithUser])
def list_my_reviews(
    skip: int = 0,
    limit: int = 200,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    reviews = (
        db.query(models.Review)
        .options(joinedload(models.Review.user))
        .filter(models.Review.user_id == user.id)
        .order_by(models.Review.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return reviews

@router.get("/reviews", response_model=List[schemas.ReviewWithUser])
def admin_list_reviews(
    skip: int = 0,
    limit: int = 200,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    role_value = user.role.value if hasattr(user.role, "value") else user.role
    if role_value != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    reviews = (
        db.query(models.Review)
        .options(joinedload(models.Review.user))
        .order_by(models.Review.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return reviews

@router.delete("/reviews/{review_id}")
def admin_delete_review(
    review_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    role_value = user.role.value if hasattr(user.role, "value") else user.role
    if role_value != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    review = db.query(models.Review).filter(models.Review.id == review_id).first()
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    db.delete(review)
    db.commit()
    return {"message": "Review deleted"}

@router.get("/agency/me", response_model=List[schemas.Package])
def list_my_agency_packages(
    skip: int = 0,
    limit: int = 100,
    country: Optional[str] = None,
    city: Optional[str] = None,
    minPrice: Optional[float] = None,
    maxPrice: Optional[float] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
    q: Optional[str] = None,
    sortBy: Optional[str] = Query("date", alias="sortBy"),
    sortOrder: Optional[str] = Query("desc", alias="sortOrder"),
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    _apply_lifecycle_updates(db)
    role_value = _role_value(user)
    if role_value not in ("agency", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    # Admins resolve to None (unchanged full access); an agency caller must own an
    # ``active`` agency (the shared dependency raises 403 otherwise).
    acting_agency = _resolve_acting_agency(db, user)

    query = db.query(models.Package).options(joinedload(models.Package.agency))
    if acting_agency is not None:
        query = query.filter(models.Package.agency_id == acting_agency.id)
    if country:
        query = query.filter(models.Package.country.ilike(f"%{country.strip()}%"))
    if city:
        query = query.filter(models.Package.city.ilike(f"%{city.strip()}%"))
    if q:
        s = f"%{q.strip()}%"
        query = query.filter(or_(models.Package.title.ilike(s), models.Package.destination.ilike(s)))
    min_price = _safe_number(minPrice)
    if min_price is not None:
        query = query.filter(models.Package.price >= float(min_price))
    max_price = _safe_number(maxPrice)
    if max_price is not None:
        query = query.filter(models.Package.price <= float(max_price))

    normalized_status = None
    if status_filter:
        try:
            normalized_status = _normalize_status(status_filter)
        except InvalidPackageStatus as exc:
            raise HTTPException(status_code=400, detail="Invalid status filter") from exc
    if normalized_status:
        query = query.filter(models.Package.status == normalized_status)

    sort_by = (sortBy or "date").strip().lower()
    sort_order = (sortOrder or "desc").strip().lower()
    desc = sort_order != "asc"
    if sort_by in ("alpha", "title"):
        order_col = models.Package.title
    elif sort_by == "price":
        order_col = models.Package.price
    else:
        order_col = models.Package.created_at
    if desc:
        query = query.order_by(order_col.desc(), models.Package.id.desc())
    else:
        query = query.order_by(order_col.asc(), models.Package.id.asc())

    packages = query.offset(skip).limit(limit).all()
    return [format_package(p) for p in packages]

@router.patch("/{package_id}/status", response_model=schemas.Package)
def update_package_status(
    package_id: int,
    body: schemas.PackageStatusUpdateRequest,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    _apply_lifecycle_updates(db)
    role_value = _role_value(user)
    if role_value not in ("agency", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    acting_agency = _resolve_acting_agency(db, user)
    pkg = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    if acting_agency is not None and pkg.agency_id != acting_agency.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")

    try:
        new_status = _normalize_status(body.status)
    except InvalidPackageStatus as exc:
        raise HTTPException(status_code=400, detail="Invalid status") from exc
    old_status = _stored_status(pkg) or "draft"

    if acting_agency is not None:
        # An agency may not publish, reject, queue or expire its own package;
        # those are moderation decisions taken by an admin.
        if new_status in AGENCY_RESTRICTED_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin approval required",
            )
        _ensure_status_transition(old_status, new_status)

    if new_status == "active":
        today = _today_utc()
        end_date = getattr(pkg, "end_date", None)
        if end_date and isinstance(end_date, datetime.date) and end_date < today:
            raise HTTPException(status_code=400, detail="Cannot set active for an expired package. Update end_date first.")

    pkg.status = new_status
    pkg.updated_at = _now_utc()
    if new_status == "archived":
        pkg.archived_at = _now_utc()
    if old_status == "archived" and new_status in ("draft", "active"):
        pkg.archived_at = None

    _log_status_change(db, pkg.id, old_status, new_status, body.reason, user.id)
    db.commit()
    db.refresh(pkg)
    return format_package(pkg)

@router.post("/{package_id}/submit", response_model=schemas.Package)
def submit_package_for_review(
    package_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    """Submit a ``draft`` (or previously ``rejected``) package for admin review.

    The owning ``active`` agency (or an admin) moves the package to ``pending``,
    where it waits for a moderation decision. Publishing is never done here.
    """
    _apply_lifecycle_updates(db)
    role_value = _role_value(user)
    if role_value not in ("agency", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    acting_agency = _resolve_acting_agency(db, user)
    pkg = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    if acting_agency is not None and pkg.agency_id != acting_agency.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")

    old_status = _stored_status(pkg) or "draft"
    if old_status not in ("draft", "rejected"):
        raise HTTPException(
            status_code=400,
            detail="Only draft or rejected packages can be submitted for review",
        )
    _ensure_status_transition(old_status, "pending")

    pkg.status = "pending"
    pkg.updated_at = _now_utc()
    _log_status_change(db, pkg.id, old_status, "pending", "submitted", user.id)
    db.commit()
    db.refresh(pkg)
    return format_package(pkg)

@router.get("/pending", response_model=List[schemas.Package])
def list_pending_packages(
    skip: int = 0,
    limit: int = 100,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    """Admin-only review queue: packages awaiting a moderation decision."""
    _require_admin(user)
    _apply_lifecycle_updates(db)
    packages = (
        db.query(models.Package)
        .options(joinedload(models.Package.agency))
        .filter(models.Package.status == "pending")
        .order_by(models.Package.updated_at.asc(), models.Package.id.asc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return [format_package(p) for p in packages]

@router.post("/{package_id}/approve", response_model=schemas.Package)
def approve_package(
    package_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    """Admin moderation: approve a ``pending`` package (``pending`` -> ``active``)."""
    _require_admin(user)
    _apply_lifecycle_updates(db)
    pkg = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    old_status = _stored_status(pkg)
    if old_status != "pending":
        raise HTTPException(status_code=400, detail="Only pending packages can be approved")
    _ensure_status_transition(old_status, "active")

    today = _today_utc()
    end_date = getattr(pkg, "end_date", None)
    if end_date and isinstance(end_date, datetime.date) and end_date < today:
        raise HTTPException(
            status_code=400,
            detail="Cannot approve an expired package. Update end_date first.",
        )

    pkg.status = "active"
    pkg.updated_at = _now_utc()
    pkg.archived_at = None
    _log_status_change(db, pkg.id, old_status, "active", "approved", user.id)
    db.commit()
    db.refresh(pkg)
    return format_package(pkg)

@router.post("/{package_id}/reject", response_model=schemas.Package)
def reject_package(
    package_id: int,
    body: schemas.PackageRejectRequest,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    """Admin moderation: reject a ``pending`` package with a mandatory reason."""
    _require_admin(user)
    _apply_lifecycle_updates(db)
    pkg = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    old_status = _stored_status(pkg)
    if old_status != "pending":
        raise HTTPException(status_code=400, detail="Only pending packages can be rejected")
    _ensure_status_transition(old_status, "rejected")

    pkg.status = "rejected"
    pkg.updated_at = _now_utc()
    _log_status_change(db, pkg.id, old_status, "rejected", body.reason, user.id)
    db.commit()
    db.refresh(pkg)
    return format_package(pkg)

@router.post("/{package_id}/duplicate", response_model=schemas.Package)
def duplicate_package(
    package_id: int,
    body: schemas.PackageDuplicateRequest,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    _apply_lifecycle_updates(db)
    role_value = _role_value(user)
    if role_value not in ("agency", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    acting_agency = _resolve_acting_agency(db, user)
    src = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not src:
        raise HTTPException(status_code=404, detail="Package not found")
    if acting_agency is not None and src.agency_id != acting_agency.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")

    try:
        duplicated_status = _normalize_status(body.status or "draft")
    except InvalidPackageStatus as exc:
        raise HTTPException(status_code=400, detail="Invalid status") from exc
    if acting_agency is not None and duplicated_status in AGENCY_RESTRICTED_STATUSES:
        # An agency copy always re-enters moderation as a draft.
        duplicated_status = "draft"

    copied = models.Package(
        title=src.title,
        description=src.description,
        price=src.price,
        status=duplicated_status,
        pricing_mode=getattr(src, "pricing_mode", None),
        base_currency=getattr(src, "base_currency", None),
        prices=getattr(src, "prices", None),
        destination=src.destination,
        country=getattr(src, "country", None),
        city=getattr(src, "city", None),
        duration_days=src.duration_days,
        capacity=src.capacity,
        start_date=body.start_date or getattr(src, "start_date", None),
        end_date=body.end_date or getattr(src, "end_date", None),
        image_url=src.image_url,
        images=_serialize_text_list(getattr(src, "images", None)),
        highlights=_serialize_text_list(getattr(src, "highlights", None)),
        included_services=_serialize_text_list(getattr(src, "included_services", None)),
        excluded_services=_serialize_text_list(getattr(src, "excluded_services", None)),
        category=src.category,
        agency_id=src.agency_id,
        created_at=_now_utc(),
        updated_at=_now_utc(),
    )
    if copied.status == "archived":
        copied.archived_at = _now_utc()
    else:
        copied.archived_at = None
    db.add(copied)
    db.commit()
    db.refresh(copied)
    _log_status_change(db, copied.id, None, copied.status, "duplicated", user.id)
    db.commit()
    return format_package(copied)

@router.post("/", response_model=schemas.Package)
def create_package(
    package: schemas.PackageCreate,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    role_value = _role_value(user)
    if role_value not in ("agency", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    acting_agency = _resolve_acting_agency(db, user)

    _apply_lifecycle_updates(db)
    pkg_data = package.model_dump()
    if acting_agency is not None:
        pkg_data["agency_id"] = acting_agency.id
    elif not pkg_data.get("agency_id"):
        raise HTTPException(status_code=400, detail="agency_id is required")
    _validate_package_image_urls(
        pkg_data.get("image_url"), pkg_data.get("images"), acting_agency
    )
    pkg_data["images"] = _serialize_text_list(pkg_data.get("images"))
    pkg_data["highlights"] = _serialize_text_list(pkg_data.get("highlights"))
    pkg_data["included_services"] = _serialize_text_list(
        _validate_service_items(_coerce_string_list(pkg_data.get("included_services")), "included_services")
    )
    pkg_data["excluded_services"] = _serialize_text_list(
        _validate_service_items(_coerce_string_list(pkg_data.get("excluded_services")), "excluded_services")
    )

    requested_status = pkg_data.get("status")
    try:
        desired_status = _normalize_status(
            requested_status if requested_status is not None else "draft"
        )
    except InvalidPackageStatus as exc:
        raise HTTPException(status_code=400, detail="Invalid status") from exc
    if acting_agency is not None and desired_status in AGENCY_RESTRICTED_STATUSES:
        # An agency always creates a draft; publishing requires the moderation
        # flow (``POST /{id}/submit`` then an admin approval).
        desired_status = "draft"
    pkg_data["status"] = desired_status
    today = _today_utc()
    end_date = pkg_data.get("end_date")
    if end_date and isinstance(end_date, datetime.date) and end_date < today:
        pkg_data["status"] = "expired"
    if pkg_data.get("status") == "archived":
        pkg_data["archived_at"] = _now_utc()
    pkg_data["created_at"] = _now_utc()
    pkg_data["updated_at"] = _now_utc()

    pricing_mode = (pkg_data.get("pricing_mode") or "auto").strip().lower()
    if pricing_mode not in ("auto", "manual"):
        raise HTTPException(status_code=400, detail="Invalid pricing_mode")
    base_currency = _normalize_currency(pkg_data.get("base_currency")) or "USD"
    pkg_data["pricing_mode"] = pricing_mode
    pkg_data["base_currency"] = base_currency

    prices = _normalize_prices(pkg_data.get("prices"))
    if pricing_mode == "manual":
        if prices is None:
            prices = {}
        base_price = _safe_number(pkg_data.get("price"))
        if base_price is not None and base_currency not in prices:
            prices[base_currency] = float(base_price)
        if not prices:
            raise HTTPException(status_code=400, detail="Manual pricing requires at least one currency price")
        if base_currency in prices:
            pkg_data["price"] = float(prices[base_currency])
        pkg_data["prices"] = json.dumps(prices)
    else:
        pkg_data["prices"] = None
        
    db_package = models.Package(**pkg_data)
    db.add(db_package)
    db.commit()
    db.refresh(db_package)
    
    _log_status_change(db, db_package.id, None, _stored_status(db_package) or "draft", "created", user.id)
    db.commit()
    return format_package(db_package)

@router.put("/{package_id}", response_model=schemas.Package)
def update_package(
    package_id: int,
    package: schemas.PackageCreate,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    role_value = _role_value(user)
    if role_value not in ("agency", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    acting_agency = _resolve_acting_agency(db, user)
    db_package = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not db_package:
        raise HTTPException(status_code=404, detail="Package not found")
    if acting_agency is not None and db_package.agency_id != acting_agency.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")
    
    _apply_lifecycle_updates(db)
    pkg_data = package.model_dump()
    if acting_agency is not None:
        pkg_data["agency_id"] = db_package.agency_id
    _validate_package_image_urls(
        pkg_data.get("image_url"), pkg_data.get("images"), acting_agency
    )
    pkg_data["images"] = _serialize_text_list(pkg_data.get("images"))
    pkg_data["highlights"] = _serialize_text_list(pkg_data.get("highlights"))
    pkg_data["included_services"] = _serialize_text_list(
        _validate_service_items(_coerce_string_list(pkg_data.get("included_services")), "included_services")
    )
    pkg_data["excluded_services"] = _serialize_text_list(
        _validate_service_items(_coerce_string_list(pkg_data.get("excluded_services")), "excluded_services")
    )

    old_status = _stored_status(db_package) or "draft"
    requested_status = pkg_data.get("status")
    try:
        new_status = _normalize_status(
            requested_status if requested_status is not None else old_status
        )
    except InvalidPackageStatus as exc:
        raise HTTPException(status_code=400, detail="Invalid status") from exc
    if acting_agency is not None and new_status != old_status:
        # An agency edit must not publish, reject, queue or expire its own
        # package; those transitions belong to the moderation flow.
        if new_status in AGENCY_RESTRICTED_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin approval required",
            )
        _ensure_status_transition(old_status, new_status)
    pkg_data["status"] = new_status
    today = _today_utc()
    end_date = pkg_data.get("end_date")
    if end_date and isinstance(end_date, datetime.date) and end_date < today:
        pkg_data["status"] = "expired"
    if pkg_data.get("status") == "archived":
        pkg_data["archived_at"] = _now_utc()
    if old_status == "archived" and pkg_data.get("status") in ("draft", "active"):
        pkg_data["archived_at"] = None
    pkg_data["updated_at"] = _now_utc()

    pricing_mode = (pkg_data.get("pricing_mode") or getattr(db_package, "pricing_mode", None) or "auto").strip().lower()
    if pricing_mode not in ("auto", "manual"):
        raise HTTPException(status_code=400, detail="Invalid pricing_mode")
    base_currency = _normalize_currency(pkg_data.get("base_currency")) or _normalize_currency(getattr(db_package, "base_currency", None)) or "USD"
    pkg_data["pricing_mode"] = pricing_mode
    pkg_data["base_currency"] = base_currency

    prices = _normalize_prices(pkg_data.get("prices"))
    if pricing_mode == "manual":
        if prices is None:
            prices = _normalize_prices(getattr(db_package, "prices", None)) or {}
        base_price = _safe_number(pkg_data.get("price"))
        if base_price is not None and base_currency not in prices:
            prices[base_currency] = float(base_price)
        if not prices:
            raise HTTPException(status_code=400, detail="Manual pricing requires at least one currency price")
        if base_currency in prices:
            pkg_data["price"] = float(prices[base_currency])
        pkg_data["prices"] = json.dumps(prices)
    else:
        pkg_data["prices"] = None
        
    for key, value in pkg_data.items():
        setattr(db_package, key, value)
        
    db.commit()
    db.refresh(db_package)
    final_status = _stored_status(db_package) or old_status
    if final_status != old_status:
        _log_status_change(db, db_package.id, old_status, final_status, "updated", user.id)
        db.commit()
    return format_package(db_package)

@router.delete("/{package_id}")
def delete_package(
    package_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    role_value = _role_value(user)
    if role_value not in ("agency", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agency access required")
    acting_agency = _resolve_acting_agency(db, user)
    db_package = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not db_package:
        raise HTTPException(status_code=404, detail="Package not found")
    if acting_agency is not None and db_package.agency_id != acting_agency.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")

    # Referential-integrity policy (§5): a package that anchors business history
    # (bookings, reviews or status-log audit entries) is archived / soft-deleted,
    # never physically removed, so financial, reputational and audit records
    # survive. Only a package with no history-critical children may be permanently
    # deleted. ``package_status_logs.package_id`` is ``RESTRICT`` in the policy, so
    # it must be part of the history check to stay compatible with that constraint.
    has_history = (
        db.query(models.Booking.id).filter(models.Booking.package_id == package_id).first() is not None
        or db.query(models.Review.id).filter(models.Review.package_id == package_id).first() is not None
        or db.query(models.PackageStatusLog.id).filter(models.PackageStatusLog.package_id == package_id).first() is not None
    )
    if has_history:
        now = _now_utc()
        db_package.status = "archived"
        db_package.archived_at = now
        db_package.updated_at = now
        db.commit()
        return {"message": "Package archived successfully", "archived": True}

    db.delete(db_package)
    db.commit()
    return {"message": "Package deleted successfully"}

@router.get("/{package_id}", response_model=schemas.Package)
def get_package(
    package_id: int,
    user: models.User | None = Depends(get_optional_user),
    db: Session = Depends(database.get_db),
):
    _apply_lifecycle_updates(db)
    package = (
        db.query(models.Package)
        .options(joinedload(models.Package.agency))
        .filter(models.Package.id == package_id)
        .first()
    )
    if not package:
        raise HTTPException(status_code=404, detail="Package not found")
    role_value = None
    if user:
        role_value = user.role.value if hasattr(user.role, "value") else user.role
    if not role_value or role_value == "user":
        if not _is_publicly_visible(package):
            raise HTTPException(status_code=404, detail="Package not found")
    if role_value == "agency" and user and user.agency_id and package.agency_id != user.agency_id:
        if not _is_publicly_visible(package):
            raise HTTPException(status_code=404, detail="Package not found")
    return format_package(package)
