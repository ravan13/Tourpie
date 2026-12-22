from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from .database import engine, Base
from .routers import users, packages, bookings, agencies, recommendations, favorites, messages, notifications, community, blog, moderation, trip_marketplace, uploads
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from .database import SessionLocal, get_db
from .models import User, UserRole
from .auth import get_password_hash, validate_strong_password
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import os 
from dotenv import load_dotenv
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Load local .env files without overriding variables already present in the OS
# environment, consistent with app/database.py and app/auth.py.
load_dotenv(BASE_DIR / ".env", override=False)
load_dotenv(BASE_DIR.parent / ".env", override=False)

_env_name = (os.getenv("TOURPIE_ENV") or os.getenv("ENVIRONMENT") or os.getenv("ENV") or "development").strip().lower()
_is_prod = _env_name in ("prod", "production")

_auto_schema_raw = os.getenv("TOURPIE_AUTO_SCHEMA")
_auto_schema_enabled = _auto_schema_raw is not None and _auto_schema_raw.strip() == "1"

if _is_prod:
    # Production schema is owned exclusively by Alembic. Never create or alter tables
    # from application startup, and reject an explicit opt-in so a misconfiguration
    # fails fast instead of silently mutating the production schema.
    if _auto_schema_enabled:
        raise RuntimeError(
            "TOURPIE_AUTO_SCHEMA must not be enabled in production. Automatic schema "
            "creation and column back-fills are disabled in production; run Alembic "
            "migrations to manage the database schema."
        )
    _auto_schema = False
else:
    # Development/test: preserve existing behaviour (default on; an explicit value wins).
    _auto_schema = True if _auto_schema_raw is None else _auto_schema_enabled

if _auto_schema:
    Base.metadata.create_all(bind=engine)

def _ensure_columns():
    logger = logging.getLogger(__name__)

    ddl = [
        "ALTER TABLE packages ADD COLUMN IF NOT EXISTS region VARCHAR",
        "ALTER TABLE packages ADD COLUMN IF NOT EXISTS package_type VARCHAR",
        "ALTER TABLE packages ADD COLUMN IF NOT EXISTS hotel_rating INTEGER",
        "ALTER TABLE packages ADD COLUMN IF NOT EXISTS transportation_type VARCHAR",
        "ALTER TABLE agencies ADD COLUMN IF NOT EXISTS subscription_status VARCHAR",
        "ALTER TABLE agencies ADD COLUMN IF NOT EXISTS custom_trip_requests_enabled BOOLEAN",
        "ALTER TABLE agencies ADD COLUMN IF NOT EXISTS countries_served TEXT",
        "ALTER TABLE agencies ADD COLUMN IF NOT EXISTS cities_served TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS preferred_language VARCHAR",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS preferred_currency VARCHAR",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS time_zone VARCHAR",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS auth_provider VARCHAR",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verification_token_hash VARCHAR",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verification_token_expires_at TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS pending_email VARCHAR",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_change_token_hash VARCHAR",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_change_token_expires_at TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_change_sent_at TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_change_rate_window_start TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_change_rate_count INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMP",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS country VARCHAR",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS city VARCHAR",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS duration INTEGER",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS transportation VARCHAR",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS visa_required BOOLEAN DEFAULT FALSE",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS travel_style VARCHAR",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS special_requirements TEXT",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS notes TEXT",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS attachments TEXT",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP",
        "ALTER TABLE trip_requests ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMP",
        "ALTER TABLE trip_request_agency_matches ADD COLUMN IF NOT EXISTS viewed_at TIMESTAMP",
        "ALTER TABLE trip_request_agency_matches ADD COLUMN IF NOT EXISTS interested_at TIMESTAMP",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS hotel_stars INTEGER",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS flight_included BOOLEAN DEFAULT FALSE",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS airport_transfer BOOLEAN DEFAULT FALSE",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS breakfast_included BOOLEAN DEFAULT FALSE",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS lunch_included BOOLEAN DEFAULT FALSE",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS dinner_included BOOLEAN DEFAULT FALSE",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS visa_support VARCHAR",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS travel_program TEXT",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS included_services TEXT",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS excluded_services TEXT",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS offer_attachments TEXT",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMP",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMP",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS revision_requested_at TIMESTAMP",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS revision_notes TEXT",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS is_bookmarked BOOLEAN DEFAULT FALSE",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS rating NUMERIC(3,2)",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS reviews_count INTEGER DEFAULT 0",
        "ALTER TABLE trip_offers ADD COLUMN IF NOT EXISTS response_time_minutes INTEGER",
        "ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS booking_code VARCHAR",
        "ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS accepted_at TIMESTAMP",
        "ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS trip_started_at TIMESTAMP",
        "ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS trip_completed_at TIMESTAMP",
        "ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMP",
        "ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS offer_snapshot TEXT",
        "ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS agreement_snapshot TEXT",
        "ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS terms_snapshot TEXT",
        "ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS notes TEXT",
    ]
    table_ddl = [
        (
            "trip_booking_timeline_events",
            """
            CREATE TABLE IF NOT EXISTS trip_booking_timeline_events (
                id SERIAL PRIMARY KEY,
                booking_id INTEGER NOT NULL REFERENCES trip_bookings(id) ON DELETE CASCADE,
                event_type VARCHAR NOT NULL,
                actor_role VARCHAR,
                actor_user_id INTEGER REFERENCES users(id),
                note TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
            """,
        ),
        (
            "trip_booking_documents",
            """
            CREATE TABLE IF NOT EXISTS trip_booking_documents (
                id SERIAL PRIMARY KEY,
                booking_id INTEGER NOT NULL REFERENCES trip_bookings(id) ON DELETE CASCADE,
                uploader_user_id INTEGER NOT NULL REFERENCES users(id),
                document_type VARCHAR DEFAULT 'other',
                filename VARCHAR,
                file_url TEXT NOT NULL,
                status VARCHAR DEFAULT 'uploaded',
                note TEXT,
                created_at TIMESTAMP DEFAULT NOW(),
                viewed_at TIMESTAMP,
                reviewed_at TIMESTAMP
            )
            """,
        ),
        (
            "trip_booking_payments",
            """
            CREATE TABLE IF NOT EXISTS trip_booking_payments (
                id SERIAL PRIMARY KEY,
                booking_id INTEGER NOT NULL REFERENCES trip_bookings(id) ON DELETE CASCADE,
                status VARCHAR DEFAULT 'waiting_payment',
                payment_method VARCHAR,
                reference_number VARCHAR,
                amount NUMERIC(10,2),
                currency VARCHAR,
                payment_date TIMESTAMP,
                note TEXT,
                agency_confirmed_at TIMESTAMP,
                agency_confirmed_by_user_id INTEGER REFERENCES users(id),
                customer_confirmed_at TIMESTAMP,
                customer_confirmed_by_user_id INTEGER REFERENCES users(id),
                created_at TIMESTAMP DEFAULT NOW()
            )
            """,
        ),
        (
            "trip_booking_checklist_items",
            """
            CREATE TABLE IF NOT EXISTS trip_booking_checklist_items (
                id SERIAL PRIMARY KEY,
                booking_id INTEGER NOT NULL REFERENCES trip_bookings(id) ON DELETE CASCADE,
                label VARCHAR NOT NULL,
                is_completed BOOLEAN DEFAULT FALSE,
                is_recommended BOOLEAN DEFAULT FALSE,
                sort_order INTEGER DEFAULT 0,
                completed_by_user_id INTEGER REFERENCES users(id),
                completed_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT NOW()
            )
            """,
        ),
        (
            "trip_booking_messages",
            """
            CREATE TABLE IF NOT EXISTS trip_booking_messages (
                id SERIAL PRIMARY KEY,
                booking_id INTEGER NOT NULL REFERENCES trip_bookings(id) ON DELETE CASCADE,
                sender_role VARCHAR NOT NULL,
                sender_user_id INTEGER NOT NULL REFERENCES users(id),
                content TEXT NOT NULL,
                attachment_url TEXT,
                is_read BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT NOW()
            )
            """,
        ),
        (
            "trip_booking_reviews",
            """
            CREATE TABLE IF NOT EXISTS trip_booking_reviews (
                id SERIAL PRIMARY KEY,
                booking_id INTEGER NOT NULL UNIQUE REFERENCES trip_bookings(id) ON DELETE CASCADE,
                trip_request_id INTEGER NOT NULL REFERENCES trip_requests(id),
                user_id INTEGER NOT NULL REFERENCES users(id),
                agency_id INTEGER NOT NULL REFERENCES agencies(id),
                rating INTEGER NOT NULL,
                comment TEXT,
                photos TEXT,
                trip_story TEXT,
                agency_response TEXT,
                agency_response_at TIMESTAMP,
                is_hidden BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT NOW()
            )
            """,
        ),
    ]
    try:
        with engine.begin() as conn:
            for stmt in ddl:
                conn.execute(text(stmt))
            for table_name, stmt in table_ddl:
                conn.execute(text(stmt))
            try:
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_timeline_events_booking_id_idx ON trip_booking_timeline_events(booking_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_timeline_events_created_at_idx ON trip_booking_timeline_events(created_at)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_documents_booking_id_idx ON trip_booking_documents(booking_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_documents_status_idx ON trip_booking_documents(status)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_payments_booking_id_idx ON trip_booking_payments(booking_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_payments_status_idx ON trip_booking_payments(status)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_checklist_items_booking_id_idx ON trip_booking_checklist_items(booking_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_checklist_items_completed_idx ON trip_booking_checklist_items(booking_id, is_completed)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_messages_booking_id_idx ON trip_booking_messages(booking_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_messages_created_at_idx ON trip_booking_messages(created_at)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_reviews_booking_id_idx ON trip_booking_reviews(booking_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_reviews_user_id_idx ON trip_booking_reviews(user_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_trip_booking_reviews_agency_id_idx ON trip_booking_reviews(agency_id)"))
            except Exception:
                logger.warning(
                    "Skipped optional index back-fill; the schema may be incomplete."
                )
    except Exception:
        logger.warning(
            "Schema column back-fill could not be applied; the database may be "
            "unavailable or the schema may be incomplete."
        )
        return

if _auto_schema:
    _ensure_columns()

def _find_user_by_email(db: Session, email: str):
    """Case-insensitive user lookup by normalized (trimmed) email."""
    return (
        db.query(User)
        .filter(text("LOWER(email) = LOWER(:email)"))
        .params(email=email)
        .first()
    )

def create_default_admin():
    logger = logging.getLogger(__name__)

    # Normalize credentials first so whitespace-only values count as missing and their
    # presence can be checked before a database session is opened.
    email = (os.getenv("DEFAULT_ADMIN_EMAIL") or "").strip()
    password = (os.getenv("DEFAULT_ADMIN_PASSWORD") or "").strip()
    full_name = os.getenv("DEFAULT_ADMIN_NAME", "Administrator")

    credentials_provided = bool(email and password)

    # Outside production, missing credentials are skipped without opening a session. In
    # production the outcome depends on whether an admin already exists, so presence is
    # re-checked after the existing-admin shortcut below.
    if not credentials_provided and not _is_prod:
        logger.warning("Default admin credentials are not configured.")
        return

    db: Session = SessionLocal()

    try:
        # In production an existing admin means bootstrap credentials are not required,
        # so startup may proceed even when they are missing, weak or stale.
        if _is_prod and db.query(User).filter(User.role == UserRole.ADMIN).first():
            logger.info("An admin account already exists; skipping default admin creation.")
            return

        if not credentials_provided:
            raise RuntimeError(
                "DEFAULT_ADMIN_EMAIL and DEFAULT_ADMIN_PASSWORD must be configured in production "
                "so the first admin account can be created safely."
            )

        # Password strength is validated only after confirming no admin exists, so an
        # already-provisioned production deployment is never blocked by a stale password.
        try:
            validate_strong_password(password)
        except ValueError as exc:
            if _is_prod:
                raise RuntimeError(
                    "DEFAULT_ADMIN_PASSWORD must be a strong password in production "
                    "(at least 8 characters including upper case, lower case, a digit "
                    "and a special character)."
                ) from exc
            logger.warning("Default admin password is too weak (%s); skipping default admin creation.", exc)
            return

        if _find_user_by_email(db, email):
            logger.info("Default admin already exists.")
            return

        admin = User(
            email=email,
            hashed_password=get_password_hash(password),
            full_name=full_name,
            role=UserRole.ADMIN,
            is_verified=True,
            is_email_verified=True,
        )

        db.add(admin)
        try:
            db.commit()
        except IntegrityError:
            # A concurrent replica may have inserted the same admin between our lookup
            # and this commit. Roll back the failed transaction and only treat the
            # conflict as benign when the expected admin now exists.
            db.rollback()
            existing = _find_user_by_email(db, email)
            if existing is None or existing.role != UserRole.ADMIN:
                raise
            logger.info("Default admin was created concurrently; treating as success.")
            return

        db.refresh(admin)

        logger.info("Default admin created.")

    except OperationalError:
        # Any database operation during bootstrap - the existing-admin lookup, the email
        # lookup and the commit - raises OperationalError when the server is unreachable.
        # Fail fast (the production policy) with one clean, credential-free message: no
        # connection URL, host, port, database name or driver detail is logged or surfaced.
        db.rollback()
        logger.error("Database is unreachable during startup; admin bootstrap aborted.")
        raise RuntimeError(
            "Database is unreachable during startup; aborting startup instead of "
            "continuing with an uninitialized application."
        ) from None
    finally:
        db.close()

@asynccontextmanager
async def lifespan(app: FastAPI):
    create_default_admin()
    yield

app = FastAPI(title="TourPie - Travel Marketplace API", lifespan=lifespan,)

def _parse_cors_origins() -> list[str]:
    raw = (os.getenv("CORS_ORIGINS") or os.getenv("TOURPIE_CORS_ORIGINS") or "").strip()
    if not raw:
        return ["http://127.0.0.1:3000"]
    return [item.strip() for item in raw.split(",") if item.strip()]

# Configure CORS
cors_origins = _parse_cors_origins()
cors_allow_credentials = (os.getenv("CORS_ALLOW_CREDENTIALS") or "1").strip() == "1"
if "*" in cors_origins:
    cors_allow_credentials = False

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=cors_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(users.router, prefix="/users", tags=["users"])
app.include_router(packages.router, prefix="/packages", tags=["packages"])
app.include_router(bookings.router, prefix="/bookings", tags=["bookings"])
app.include_router(agencies.router, prefix="/agencies", tags=["agencies"])
app.include_router(recommendations.router, prefix="/recommendations", tags=["recommendations"])
app.include_router(favorites.router, prefix="/favorites", tags=["favorites"])
app.include_router(messages.router, prefix="/messages", tags=["messages"])
app.include_router(notifications.router, prefix="/notifications", tags=["notifications"])
app.include_router(community.router, prefix="/community", tags=["community"])
app.include_router(blog.router, prefix="/blog", tags=["blog"])
app.include_router(moderation.router, prefix="/moderation", tags=["moderation"])
app.include_router(trip_marketplace.router, tags=["trip_marketplace"])
app.include_router(uploads.router, prefix="/uploads", tags=["uploads"])

@app.get("/")
async def root():
    return {"message": "Welcome to TourPie API"}


@app.get("/health", tags=["monitoring"])
async def health_check():
    return {
        "status": "ok",
        "service": "tourpie-api",
        "version": "1.7-rc1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/ready", tags=["monitoring"])
async def readiness_check(db: Session = Depends(get_db)):
    """Readiness probe: 200 only when the database answers ``SELECT 1``, else 503.

    The session lifecycle is owned by ``get_db`` (closed in its ``finally``), so the
    handler never closes the session itself.
    """
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False

    payload = {
        "status": "ok" if db_ok else "degraded",
        "checks": {
            "database": "ok" if db_ok else "error",
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if db_ok:
        return payload
    return JSONResponse(status_code=503, content=payload)
