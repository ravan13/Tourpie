# Backup & Recovery Runbook

**Workstream:** Task 37 — Backup & Recovery (Step 2)
**Status:** Tooling + runbook. Infrastructure (bucket, credentials, scheduler) is **not** provisioned yet.
**Targets:** RPO ≤ 24 h · RTO ≤ 4 h

TourPie's PostgreSQL database is the source of truth for all application data. This
document describes how it is backed up to encrypted offsite storage and how it is
restored. The tooling lives in `backend/scripts/` and is intentionally **provider
independent**: it dumps any PostgreSQL database the application already points at and
uploads to any S3-compatible bucket.

> The committed scripts have **not** been run against any database. Every path below
> executes only against a database you explicitly supply; nothing here touches
> production automatically.

---

## 1. What the tooling does

`backend/scripts/backup_db.py`:

1. `pg_dump --format=custom` straight into a private temporary file (custom format:
   compressed, restorable selectively with `pg_restore`).
2. Encrypts the dump with **age** to a configured public recipient, so plaintext never
   leaves the host and the bucket only ever holds ciphertext.
3. Uploads the encrypted artifact to the dedicated backup bucket using **separate,
   least-privilege** credentials.
4. Verifies the stored object against the local artifact — its **size** and its **true
   SHA-256**. A matching server-computed checksum short-circuits; otherwise the stored
   bytes are downloaded and hashed. Object **metadata is never trusted as proof** of
   integrity, and the backup is only considered successful after this passes.
5. Prunes expired artifacts per the retention policy — **only after** a verified upload.
   Retention never runs when verification fails.

`backend/scripts/restore_db.py` downloads a chosen object, verifies it, decrypts it,
confirms the target is an **empty** database, and `pg_restore`s it into that fresh,
explicitly supplied, non-production database.

Credentials never appear on a command line (they are passed via `PG*` environment
variables) and never reach a log or exception message (all such text is scrubbed by
`SecretRedactor`).

---

## 2. Configuration

### Database (reused, unchanged)
The dump uses the same resolution as the application (`app.database.build_postgres_url`):

| Variable | Purpose |
|---|---|
| `DATABASE_URL` (preferred) | full PostgreSQL URL |
| `DATABASE_HOST` / `DATABASE_PORT` / `DATABASE_NAME` / `DATABASE_USER` / `DATABASE_PASSWORD` | discrete alternative |
| `DATABASE_SSLMODE` | TLS mode (production defaults to `require`) |

### Backup destination (separate credentials — never the app storage keys)

| Variable | Required | Purpose |
|---|---|---|
| `BACKUP_S3_ENDPOINT_URL` | yes | S3-compatible endpoint (e.g. R2) |
| `BACKUP_S3_BUCKET` | yes | dedicated backup bucket |
| `BACKUP_S3_ACCESS_KEY_ID` | yes | backup-only access key |
| `BACKUP_S3_SECRET_ACCESS_KEY` | yes | backup-only secret |
| `BACKUP_S3_REGION` | no | default `auto` |
| `BACKUP_S3_PREFIX` | no | key prefix, default `postgres/` |
| `BACKUP_AGE_RECIPIENT` | yes | age **public** key (recipient) |
| `BACKUP_TMP_DIR` | no | temp directory for staging artifacts |
| `BACKUP_PG_DUMP` / `BACKUP_AGE_BINARY` | no | tool paths (defaults `pg_dump` / `age`) |

### Restore-only

| Variable | Purpose |
|---|---|
| `BACKUP_AGE_IDENTITY` | path to the age **private** key (kept secret / offline) |
| `BACKUP_PG_RESTORE` | `pg_restore` path (default `pg_restore`) |
| `BACKUP_PSQL` | `psql` path used for the empty-target probe (default `psql`) |

### Retention

| Variable | Default | Meaning |
|---|---|---|
| `BACKUP_RETENTION_DAILY` | `7` | newest artifacts kept unconditionally |
| `BACKUP_RETENTION_WEEKLY` | `4` | newest artifact per ISO week, per bucket |
| `BACKUP_RETENTION_MONTHLY` | `6` | newest artifact per calendar month, per bucket |

A backup is retained when it is one of the newest **daily** artifacts, or the newest
artifact of one of the last **weekly** weeks, or of one of the last **monthly** months
(the union is kept). `daily` is clamped to at least 1 so a misconfiguration can never
select every artifact for deletion.

---

## 3. Prerequisites

- `pg_dump` / `pg_restore` / `psql` (**PostgreSQL client**) with a major version ≥ the
  server's. These are **not** part of the Python dependencies and must be installed in
  the backup image / worker (`psql` is used only by the restore empty-target probe).
- `age` (`https://age-encryption.org`) on the backup host for encryption, and where a
  restore is performed.
- `boto3` (already a backend dependency) for the S3 client.
- An age key pair. Generate once:

  ```sh
  age-keygen -o age-identity.txt        # keep OFFLINE / in a secret manager
  # the printed "public key: age1..." value goes into BACKUP_AGE_RECIPIENT
  ```

---

## 4. Running a backup (manual)

```sh
cd backend
.venv/Scripts/python.exe scripts/backup_db.py --verbose
```

Optional overrides: `--keep-daily N`, `--keep-weekly N`, `--keep-monthly N`,
`--prefix <key-prefix>`, `--dry-run` (validate configuration and exit without dumping,
uploading or pruning).

Exit codes: `0` success · `1` runtime failure · `2` configuration error.

**Scheduling:** an **external** job drives this on a daily cadence (Railway cron or a
GitHub Actions schedule — see the architecture note). There is deliberately **no
in-application scheduler**.

---

## 5. Manual pre-migration backup procedure

Production schema is owned by Alembic and is **never** auto-migrated. Before running
`alembic upgrade head` against a production database, always take a fresh, verified
backup first:

1. Confirm the environment is **not** production-in-name at the point of dumping but
   targets the production `DATABASE_URL` (the dump is read-only).
2. Run a backup and confirm it succeeded **and verified** (the log prints
   `Backup verified: <key>`):

   ```sh
   cd backend
   .venv/Scripts/python.exe scripts/backup_db.py
   ```

3. Record the produced object key (`postgres/tourpie-<timestamp>.pgcustom.age`) in the
   change ticket / deployment log.
4. Only then run the migration:

   ```sh
   .venv/Scripts/python.exe -m alembic upgrade head
   ```

5. If the migration fails, restore into a **separate** database (Section 6) to inspect,
   or promote a restored database following your incident process. Never restore over
   the live production database while it is in use.

---

## 6. Restore procedure

Restores are **refused** when the environment is production, and the target must be an
explicitly supplied **fresh, non-production** database. The command requires:

- `--target-url` — the explicit restore target (its own credentials);
- `--backup-key` — the object key to restore;
- `--age-identity` — the private key that decrypts the artifact;
- `--confirm <dbname>` — must exactly equal the target database name (proof of intent).

Example:

```sh
cd backend
.venv/Scripts/python.exe scripts/restore_db.py \
  --target-url postgresql://app:secret@localhost:5432/tourpie_restore_test \
  --backup-key postgres/tourpie-20261206T020000Z.pgcustom.age \
  --age-identity /secure/age-identity.txt \
  --confirm tourpie_restore_test
```

The tool refuses to run when any of the following is true: the environment is
production; `--target-url` is missing; the target database is **not empty** (any
existing relation is reported and the run aborts before downloading or restoring); the
target resolves to the same database (host + name) as the source; the target database
name matches the source database or a production-looking name (`prod` / `production` /
`live`); or `--confirm` does not match the target database name.

The empty-target probe runs a read-only query (`SELECT count(*)` over
`information_schema.tables`, ignoring system schemas) against the target and aborts if
it finds any application object. Create the target as a **new, empty database** before
restoring.

**Restore drill (recommended monthly):** restore the latest artifact into a throwaway
database, confirm row counts / key tables, and record the wall-clock restore time so the
RTO stays validated as the database grows.

---

## 7. Operational notes & risks

- **Key custody:** losing the age private key makes every backup unrecoverable. Escrow
  it in a secret manager and document recovery. Consider a second recipient.
- **RPO bound:** daily logical dumps cannot provide point-in-time recovery; worst-case
  loss is up to the backup interval (≤ 24 h).
- **RTO:** validate a full `pg_restore` completes within 4 h at the current database
  size; restore time grows with data volume.
- **Tool versions:** `pg_dump`/`pg_restore` must match or exceed the server major
  version, otherwise the dump/restore fails.
- **Least privilege:** the backup credentials should permit only the required object
  operations on the backup prefix — never reuse the application's storage keys.
- **Uploads are not in the dump:** files under the storage service (local disk / R2) are
  not part of a PostgreSQL dump; ensure object storage is durable (R2) or backed up
  separately.
- **Monitoring:** alert when a scheduled backup exits non-zero or a day passes with no
  new artifact; a silent backup gap defeats the entire control.
