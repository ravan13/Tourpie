# TourPie — Deployment & Environment Guide

Repository-level deployment and environment reference. It documents what is
**committed in this repository** and clearly separates it from what must be
configured in the hosting dashboards (Railway / Vercel), which cannot be verified
from the code.

> Nothing in this document has been executed against live infrastructure. No
> deployment, migration, backup or restore was run while producing it.

---

## 1. Topology

| Piece | Host | Runtime | Source root |
|---|---|---|---|
| API | Railway (Railpack builder) | Python 3.11 | `backend/` |
| Frontend | Vercel | Node.js 20 (Next.js 15) | `frontend/` |
| Database | Railway managed PostgreSQL | — | — |
| Backup job | Railway (separate service) | Python 3.11 | `backend/` |

Environment templates committed for contributors:

- Root: [`.env.example`](../.env.example) → copy to `.env`
- Backend: [`backend/.env.example`](../backend/.env.example) → copy to `backend/.env`
- Frontend: [`frontend/.env.example`](../frontend/.env.example) → copy to `frontend/.env.local`

All three contain placeholders only. The real files (`.env`, `backend/.env`,
`frontend/.env*`) are Git-ignored; the `!.env.example` rules in
[`.gitignore`](../.gitignore) and [`frontend/.gitignore`](../frontend/.gitignore)
keep only the templates tracked.

---

## 2. Backend — Railway

### Runtime

- **Python 3.11**, pinned by [`backend/.python-version`](../backend/.python-version).
  This is the file Railpack reads first (mise-compatible), ahead of `runtime.txt`,
  so it controls the interpreter for the API service.
- Dependencies come from [`backend/requirements.txt`](../backend/requirements.txt)
  (all versions pinned). Railpack installs them with pip during the build.

### Build

- Builder: **Railpack** (Railway's current default; Nixpacks is in maintenance mode).
- Railway service **root directory: `backend/`**.
- No `railpack.json`, `railway.json`, `railway.toml`, `Procfile`, `nixpacks.toml`
  or `Dockerfile` is committed for the API service — the build plan is
  Railpack's auto-detected Python plan plus `.python-version`.

### Start command

> **Not committed.** There is no start-command file in the repository, so the
> exact command lives in the Railway service settings and cannot be verified from
> the code. Confirm it in the Railway dashboard.

The application's ASGI object is `app.main:app` (see
[`backend/app/main.py`](../backend/app/main.py)). The expected start command is:

```sh
uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

`$PORT` is injected by Railway; binding to `0.0.0.0` is required for the platform
health check to reach the container. **Verify** the deployed value matches before
relying on it.

### Health & readiness endpoints

Defined in [`backend/app/main.py`](../backend/app/main.py):

| Path | Purpose | Behaviour |
|---|---|---|
| `GET /health` | Liveness | Always `200`; returns `status`, `service`, `version`, `timestamp`. |
| `GET /ready` | Readiness | `200` when the database answers `SELECT 1`, otherwise `503` with `status: "degraded"`. |

Use `/ready` for the Railway health check (it reflects database availability);
use `/health` for a simple liveness probe.

### Backend environment variables

Set these on the Railway **API** service (and in `backend/.env` locally). Required
= the app is misconfigured or degraded without it in production.

| Variable | Required | Default | Used by |
|---|---|---|---|
| `TOURPIE_ENV` / `ENVIRONMENT` / `ENV` | prod only | `development` | database, auth, main, seed (`prod`/`production` enables strict checks) |
| `SECRET_KEY` | **yes** (prod) | dev key | [`app/auth.py`](../backend/app/auth.py) — JWT signing |
| `DATABASE_URL` | **yes**\* | — | [`app/database.py`](../backend/app/database.py) `build_postgres_url()` |
| `DATABASE_HOST` / `DATABASE_PORT` / `DATABASE_NAME` / `DATABASE_USER` / `DATABASE_PASSWORD` | \* | `127.0.0.1` / `5432` / `tourpie` / `postgres` / — | discrete DB alternative when `DATABASE_URL` is unset |
| `DATABASE_SSLMODE` | no | `require` (prod) / `prefer` (dev) | TLS mode for the DB connection |
| `DATABASE_SSLROOTCERT` | no | — | CA path for `verify-ca` / `verify-full` |
| `DATABASE_CONNECT_TIMEOUT` | no | `5` | DB connect timeout (seconds) |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `DB_POOL_RECYCLE` | no | `5` / `10` / `1800` | connection pool tuning |
| `TOURPIE_AUTO_SCHEMA` | no | dev `1`, prod `0` | dev-only startup schema creation; **must not be `1` in production** |
| `CORS_ORIGINS` / `TOURPIE_CORS_ORIGINS` | **yes** | `http://127.0.0.1:3000` | [`app/main.py`](../backend/app/main.py) allowed origins |
| `CORS_ALLOW_CREDENTIALS` | no | `1` | credentialed CORS toggle |
| `FRONTEND_BASE_URL` | **yes** | — | email link base URL (falls back to `NEXT_PUBLIC_SITE_URL`) |
| `DEFAULT_ADMIN_EMAIL` / `DEFAULT_ADMIN_PASSWORD` / `DEFAULT_ADMIN_NAME` | **yes** (first deploy) | — / — / `Administrator` | first-admin bootstrap |
| `EMAIL_PROVIDER` | no | auto (`resend` if key set, else `smtp`) | email transport selection |
| `RESEND_API_KEY` / `RESEND_FROM` | **yes** (Resend) | — | [`app/auth.py`](../backend/app/auth.py), [`app/services/email_service.py`](../backend/app/services/email_service.py) |
| `EMAIL_FROM` | no | — | [`app/services/email_service.py`](../backend/app/services/email_service.py) |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` / `SMTP_FROM` / `SMTP_TLS` / `SMTP_SSL` | no | `587` / — / — / `SMTP_USER` / `true` / `0` | SMTP fallback transport |
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` / `TWILIO_FROM` | no | — | phone OTP (falls back to debug console) |
| `BRAND_NAME` | no | `TourPie` | email branding |
| `EMAIL_DEBUG_TO_CONSOLE` / `SMS_DEBUG_TO_CONSOLE` / `AUTH_DEBUG_DELIVERY` / `AUTH_DEBUG_OTP` | no | `0` | debug-only delivery shortcuts |
| `ACCESS_TOKEN_EXPIRE_*`, `OTP_*`, `EMAIL_*_LINK_EXPIRE_HOURS`, `IMPERSONATION_TOKEN_EXPIRE_MINUTES` | no | see code | token / OTP lifetimes |
| `AUTH_ATTEMPT_WINDOW_SECONDS`, `AUTH_MAX_FAILED_PER_ACCOUNT`, `AUTH_MAX_FAILED_PER_IP`, `AUTH_LOCKOUT_SECONDS`, `AUTH_LOCKOUT_MAX_SECONDS` | no | `900` / `5` / `20` / `60` / `900` | login rate limiting |
| `PACKAGE_LIFECYCLE_THROTTLE_SECONDS`, `AUTO_ARCHIVE_DAYS` | no | `0` / `30` | package lifecycle job |
| `MAX_AGENCY_MEDIA_UPLOAD_BYTES`, `MAX_BOOKING_DOCUMENT_UPLOAD_BYTES`, `MAX_AGENCY_UPLOAD_BYTES` | no | `20971520` / `10485760` / `5242880` | upload size ceilings |
| `STORAGE_PROVIDER`, `STORAGE_DIR`, `STORAGE_PUBLIC_BASE_URL` | no | `local` | [`app/services/storage.py`](../backend/app/services/storage.py) |
| `R2_ENDPOINT_URL`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_REGION`, `R2_PUBLIC_URL`, `R2_PRESIGNED_URL_EXPIRY` | **yes** when `STORAGE_PROVIDER=r2` | `auto` / `900` | Cloudflare R2 storage backend |
| `SQLITE_PATH` | no | `backend/tourpie.db` | one-off `migrate_sqlite_to_postgres.py` |

\* Either `DATABASE_URL` **or** the discrete `DATABASE_*` parts must be set. When
`DATABASE_URL` is present it wins.

---

## 3. Frontend — Vercel

### Runtime

- **Node.js 20**, pinned in two places:
  - [`frontend/.nvmrc`](../frontend/.nvmrc) → `20`
  - [`frontend/package.json`](../frontend/package.json) → `"engines": { "node": "20.x" }`
- Framework: **Next.js 15** (`^15.5.6`), React 19.

### Build & start

From [`frontend/package.json`](../frontend/package.json) scripts:

| Step | Command |
|---|---|
| Install | `npm ci` (Vercel default) |
| Build | `npm run build` → `next build` |
| Start | `npm run start` → `next start` |

Vercel auto-detects Next.js, so no `vercel.json` is committed. Set the project
**root directory to `frontend/`**.

### Frontend environment variables

Set these on the Vercel project (and locally in `frontend/.env.local`).

| Variable | Required | Default | Used by |
|---|---|---|---|
| `BACKEND_BASE_URL` | **yes** (deploy) | `http://127.0.0.1:8080` | server-side proxy [`src/app/api/[...path]/route.ts`](../frontend/src/app/api/%5B...path%5D/route.ts) |
| `NEXT_PUBLIC_SITE_URL` | **yes** (deploy) | `http://127.0.0.1:3000` | `layout.tsx`, `sitemap.ts`, `robots.ts` (canonical URLs) |
| `NEXT_PUBLIC_API_URL` | no | — | proxy fallback only; **not** the primary path |
| `NEXT_PUBLIC_SESSION_TIMEOUT_{ADMIN,AGENCY,USER}_MINUTES` | no | `15` / `30` / `60` | [`src/components/Navbar.tsx`](../frontend/src/components/Navbar.tsx) |
| `NEXT_PUBLIC_SESSION_TIMEOUT_WARNING_SECONDS` | no | `60` | `Navbar.tsx` warning lead time |
| `NEXT_PUBLIC_DEBUG_REDIRECTS`, `NEXT_PUBLIC_DEBUG_AUTH` | no | `0` | development debug flags |

> The frontend talks to the API through the same-origin proxy route
> (`/api/[...path]` → `BACKEND_BASE_URL`). Keep `BACKEND_BASE_URL` server-side
> only; it never needs a `NEXT_PUBLIC_` prefix.

---

## 4. Alembic migration procedure

The production schema is owned exclusively by **Alembic**. Application startup
never creates or alters the production schema (`TOURPIE_AUTO_SCHEMA=1` is rejected
in production — see [`backend/app/main.py`](../backend/app/main.py)). The database
URL is resolved at runtime in [`backend/alembic/env.py`](../backend/alembic/env.py)
via `build_postgres_url()`, so `alembic.ini` holds no URL.

Run Alembic from `backend/` with the project environment loaded:

```sh
cd backend
.venv/Scripts/python.exe -m alembic <command>
```

| Command | Effect on the database | Approval |
|---|---|---|
| `alembic history` | none (reads files) | not required |
| `alembic heads` | none (reads files) | not required |
| `alembic current` | read-only connect | not required |
| `alembic upgrade head --sql` | none (prints SQL) | not required |
| `alembic upgrade head` | **mutates the schema** | **REQUIRES APPROVAL** |
| `alembic upgrade <rev>` / `downgrade <rev>` | **mutates the schema** | **REQUIRES APPROVAL** |
| `alembic revision --autogenerate -m "..."` | connects + **writes a new migration file** | **REQUIRES APPROVAL** |
| `alembic stamp <rev>` | rewrites the version table | **REQUIRES APPROVAL** |

**Pre-migration requirement:** take and verify a fresh database backup before any
schema-mutating command. See [BACKUP_RECOVERY.md](./BACKUP_RECOVERY.md) §5.

Full deploy sequence for a schema change:

1. Take a verified backup (see §5 of the backup runbook).
2. Review `alembic upgrade head --sql` output (offline, no DB writes).
3. **With approval**, run `alembic upgrade head`.
4. Confirm with `alembic current`.

---

## 5. Backup service (separate configuration)

The nightly database backup runs as its **own Railway service**, not as part of
the API. It shares the `backend/` source root but must not reuse the API service's
image or credentials.

- Build config: [`backend/railpack.backup.json`](../backend/railpack.backup.json)
- Railway build variable to select it (because it is intentionally *not* named
  `railpack.json`): **`RAILPACK_CONFIG_FILE=railpack.backup.json`**
- It pins Python 3.11 and installs the `postgresql-client` and `age` runtime
  packages the job needs.

Configuration lives in a **separate `BACKUP_*` namespace** (never the app's
storage keys). See [BACKUP_RECOVERY.md](./BACKUP_RECOVERY.md) for the full list:
`BACKUP_S3_ENDPOINT_URL`, `BACKUP_S3_BUCKET`, `BACKUP_S3_ACCESS_KEY_ID`,
`BACKUP_S3_SECRET_ACCESS_KEY`, `BACKUP_S3_REGION`, `BACKUP_S3_PREFIX`,
`BACKUP_AGE_RECIPIENT`, `BACKUP_TMP_DIR`, `BACKUP_PG_DUMP`, `BACKUP_AGE_BINARY`,
plus the retention pairs (`BACKUP_RETENTION_DAILY/WEEKLY/MONTHLY`) and the
restore-only `BACKUP_AGE_IDENTITY`, `BACKUP_PG_RESTORE`, `BACKUP_PSQL`.

> The backup and restore tooling has **not** been executed. Infrastructure (bucket,
> credentials, scheduler) is not provisioned; do not run it without approval.

---

## 6. Known gaps

- **No API start command is committed.** It must be confirmed/set in the Railway
  service settings (see §2). This is the one deployment detail this guide cannot
  verify from the repository.
- **No `README.md` exists** at the repository root, so there was no README to
  reconcile against the code.
- Production secrets (DB password, `SECRET_KEY`, Resend key, R2 keys, Twilio,
  SMTP) are **not** in the repository — they must be provisioned in Railway /
  Vercel as described above.
