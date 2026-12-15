# Referential Integrity & Deletion Policy

**Status:** Approved — 2026-11-29 (documentation only; not yet implemented in schema)
**Provisional addendum:** 2026-12-16 — decisions **P-2** (community author retention)
and **P-4** (retention and purge) recorded as **provisional**, pending formal
business/legal approval. See §12.
**Workstream:** Task 35 — Timezone & Foreign Keys, Step 5
**Branch:** `sprint/02-database-storage`
**Scope:** Policy definition and audit record. No code, model, or migration changes are included.

---

## 1. Purpose and scope

This document defines TourPie's approved policy for **deleting, retaining, archiving
and anonymizing** records, and the **referential-integrity intent** for every
parent/child relationship in the backend data model.

It exists because the current codebase has **no declared database-level delete
behavior**: no SQLAlchemy `ForeignKey` uses `ondelete`/`onupdate`, and no Alembic
migration creates a `ForeignKeyConstraint` with delete semantics. Every foreign
key therefore runs on PostgreSQL's default `NO ACTION`. Deletion outcomes today
are decided entirely by application code and by ORM `cascade` settings, which may
or may not match the business requirements below.

**In scope:** policy per relationship; the distinction between deactivation,
soft deletion, anonymization and permanent deletion; conflicts between current
ORM behavior and this policy; and the migration/testing work required to realize
the policy.

**Out of scope (this document):** implementing any change. No models, migrations,
routers, utilities or tests are modified here.

### Approved principles

1. Users and agencies use **soft deletion or anonymization**, not routine hard deletion.
2. Booking, payment, financial, review, document, message and audit history must
   **not** disappear through automatic cascade deletion.
3. Agency packages are **archived** rather than deleted when business history exists.
4. Disposable operational records **may** use `CASCADE` where appropriate.
5. Nullable actor references **may** use `SET NULL` where retaining the audit record
   matters more than retaining the actor reference.
6. Conversations and dispute-related messages are **retained or archived**.
7. ORM `cascade` behavior must **not** be assumed to define database-level deletion policy.
8. Permanent deletion is a **separate, explicitly controlled operation**.

---

## 2. Deletion concepts

These four operations are distinct and must not be conflated. The application
must choose deliberately between them; "delete" in a product requirement does not
automatically mean permanent deletion.

| Operation | Data effect | Reversible? | Typical trigger |
|---|---|---|---|
| **Account deactivation** | Account is disabled (e.g. banned / suspended); all rows and history remain intact. | Yes | Admin ban, subscription expiry, voluntary suspension. |
| **Soft deletion** | A status/flag is set (e.g. `status = "deleted"`, `archived`) and the record is filtered out of normal reads; underlying row and its relationships are preserved. | Yes | User/agency "delete account", package retirement. |
| **Anonymization** | Identifying fields are scrubbed/rewritten (email, name, phone, address) while the row and its business links remain so that history stays attributable to "a user", not a person. | Partially (PII is unrecoverable) | User deletion where financial/audit history must be retained. |
| **Permanent deletion** | The row is physically removed (`DELETE`). Dependent rows are either blocked, unlinked, or deleted according to policy. | No | Explicit, separately authorised purge; retention expiry; test cleanup. |

**Policy:** routine product flows use deactivation, soft deletion and
anonymization. Permanent deletion is reserved for (a) disposable operational
records, and (b) an explicit, separately controlled purge process that honours
retention rules and financial/audit requirements.

---

## 3. User deletion and retention policy

**Current behavior (as implemented):** the admin endpoint
`admin_delete_user` (`backend/app/routers/users.py`) performs an
**anonymization + ban**, not a physical delete. It rewrites identifying fields
and restricts the account; user-owned history rows are not removed. There is no
self-service hard-delete endpoint for users.

**Approved policy**

- User "deletion" = **anonymize + deactivate**. No routine hard deletion of `users` rows.
- Personal identifiers (email, full name, phone, address, avatar) are scrubbed or
  replaced with non-identifying placeholders.
- Rows that reference the user and carry business value are **retained**:
  bookings, reviews, trip bookings, payments, documents, audit/timeline events,
  messages and conversations.
- Display layers should render a neutral label (e.g. "Deleted user") for an
  anonymized or null author, rather than failing or exposing stale PII.
- If a user is ever truly purged (see §12, separate controlled operation), the
  policy would be: `RESTRICT` on NOT NULL financial/audit references (they must be
  resolved explicitly first) and `SET NULL` on nullable actor references (the
  record survives, the actor link is cleared).

**Rationale:** user accounts are entangled with financial and reputational
records; destroying them on user request would break booking history, reviews,
dispute evidence and audit trails.

---

## 4. Agency deletion and retention policy

**Current behavior (as implemented):** `delete_agency`
(`backend/app/routers/agencies.py`) is a **soft delete**: it marks the agency
`status = "deleted"`, rewrites/clears identifying fields, unlinks staff
(`users.agency_id = NULL`) and **archives** the agency's packages.

**Approved policy**

- Agency "deletion" = **soft deletion + anonymization**. No routine hard deletion of `agencies` rows.
- Suspension (temporary block) is distinct from deletion (permanent retirement):
  both are status values; neither removes rows.
- Packages are **archived**, never deleted, when business history exists.
- Staff links (`users.agency_id`) are **nulled** (SET NULL semantics) so accounts
  survive independently of the agency.
- `packages.agency_id` (nullable in the model today) → **`RESTRICT`**: a package
  carries agency attribution and must not be silently detached or removed with its
  agency. Because the column is nullable, `RESTRICT` does **not** protect an agency
  from packages whose `agency_id` is `NULL`; app-level archival (§5) is the primary
  safeguard until the nullability decision in §12 (#6) is resolved.
- Agency-linked financial and contractual history (trip bookings, payments,
  reviews, offers, messages) is **retained**.

**Rationale:** agencies are counterparties in financial relationships; removing
them would orphan bookings and payment history and destroy dispute evidence.

---

## 5. Package deletion policy

**Current behavior:** `delete_package` (`backend/app/routers/packages.py`) is a
**hard delete** available to the owning agency and admins. A package can be
referenced by `bookings`, `reviews`, `favorites`, `conversations` and
`package_status_logs`.

**Approved policy**

- Packages with **business history** (bookings, reviews, status logs) must be
  **archived / soft-deleted**, not physically deleted. The existing `status`
  values include `archived`; use them.
- A package may be **permanently deleted only** when it has no history-critical
  children.
- `bookings.package_id` and `reviews.package_id` → **`RESTRICT`** at the database
  level, so a package with history cannot be removed by any path.
- `favorites.package_id` (NOT NULL) → **`CASCADE`** (a bookmark is disposable).
- `conversations.package_id` (nullable) → **`SET NULL`** (a conversation outlives
  the package).
- `package_status_logs.package_id` (NOT NULL) → **`RESTRICT`** (audit trail).

**Rationale:** a package is the anchor for bookings and ratings; silently
deleting it would erase financial and reputational history.

---

## 6. Booking and financial retention policy

**Current behavior:** `delete_booking` (`backend/app/routers/bookings.py`) is an
admin-only hard delete. The classic `Booking` table is a **leaf** — no other
table references `bookings.id`.

**Approved policy**

- Booking records and all financial artifacts are **retained**. They must never be
  removed as a side effect of deleting a user, agency or package.
- Prefer **soft deletion** (existing `status` values such as `cancelled`) over
  physical deletion for the classic `Booking` row.
- `bookings.user_id` / `bookings.package_id` (both nullable) → **`RESTRICT`**;
  a hard "purge" path, if ever needed, must run as an explicit controlled
  operation (§12), not as an automatic cascade.
- `RESTRICT` on `bookings.user_id` / `bookings.package_id` constrains deletion of
  the **parent** (a user or package still referenced by a booking cannot be
  deleted); it does **not** block deleting the booking row itself, so an admin-only
  `delete_booking` remains technically compatible with `RESTRICT`. Because both
  columns are nullable, the protection is incomplete: a booking whose `user_id` or
  `package_id` is `NULL` does not reference anything and therefore protects no
  parent. The classic-`Booking` hard-delete question (§12 #3) is therefore coupled
  to this rule — retaining an admin hard delete allows booking history to be
  destroyed despite `RESTRICT`.
- Payment records (`trip_booking_payments`), documents, timeline events and
  checklist items are **retained** (see §8).

**Rationale:** bookings and payments are financial records subject to
reconciliation, accounting and dispute requirements.

---

## 7. TripRequest and TripOffer retention policy

**Current behavior:** `delete_trip_request` (`backend/app/routers/trip_marketplace.py`)
hard-deletes a request but only when its status is `draft`, `cancelled`,
`expired` or `archived`. ORM cascades remove `trip_request_agency_matches` and
`trip_offers`. It has **no** relationship (and therefore no cascade) to
`trip_bookings`, `trip_booking_reviews`, `trip_offer_messages`,
`trip_offer_notifications` or `offer_comparisons`, which also reference the
request.

**Approved policy**

- TripRequests and TripOffers that have produced a TripBooking or comparable
  history are **retained / archived**, not hard-deleted.
- `trip_request_agency_matches.trip_request_id` → **`CASCADE`** (matching scaffolding).
- `trip_offers.trip_request_id` → **`RESTRICT`** at DB + **soft delete** at app
  (offers should not vanish silently).
- `trip_bookings.trip_request_id`, `trip_booking_reviews.trip_request_id`,
  `trip_offer_messages.trip_request_id` → **`RESTRICT`** (financial + dispute history).
- `offer_comparisons.trip_request_id` / `.trip_offer_id` (NOT NULL) → **`RESTRICT`**.
- `trip_offer_notifications.*` (nullable) → **`SET NULL`**.
- `trip_offer_messages.trip_offer_id` (nullable) → **`SET NULL`** (keep the
  message if the offer row is ever purged).
- `trip_bookings.trip_offer_id` (NOT NULL) → **`RESTRICT`** (a booking must not be
  cascade-deleted with its offer).

**Rationale:** the request/offer lifecycle feeds directly into bookings and
disputes; automatic cascades across it risk destroying transaction evidence.

---

## 8. TripBooking child-record retention policy

`TripBooking` is the transactional core. Its children are timeline events,
documents, payment records, checklist items, messages and the single review.

**Approved policy**

- All TripBooking child records are **retained**. They must not be removed by
  automatic cascade from a user, agency, package or request deletion.
- At the database level, the children of `trip_bookings` (and
  `trip_bookings.user_id` / `.agency_id` / `.trip_request_id` / `.trip_offer_id`)
  → **`RESTRICT`**.
- If a genuine purge is ever required, it is an **explicit, ordered, controlled
  operation** (payments → documents → timeline → checklist → messages → review →
  booking), never an implicit cascade.
- Disposable operational children elsewhere (`user_sessions`, `notifications`,
  `agency_availability`, `agency_team_members`, and community **post-owned**
  scaffolding such as `community_comments` / `community_post_likes` /
  `community_post_bookmarks` whose parent is a post) → **`CASCADE`**. The
  **author** relationship (`*.user_id` on community rows) is **not** covered here
  and remains unresolved (§10a, §12 #2).

**Rationale:** payments and audit events are the least replaceable records in the
system; cascade deletion of them would be an uncontrolled financial-data loss.

---

## 9. Conversation, message and community content policy

**Current behavior:** `Conversation.messages` and `CommunityPost`'s comments /
likes / bookmarks use ORM `cascade="all, delete-orphan"`; community delete
endpoints hard-delete posts and comments.

**Approved policy**

- Conversations and messages are **retained or archived**, because they are used
  for dispute resolution. Prefer archiving a conversation over deleting it.
- `conversations.user_id` / `.agency_id` (NOT NULL) → **`RESTRICT`**;
  `conversations.package_id` (nullable) → **`SET NULL`**.
- `messages.conversation_id` (NOT NULL) → **`RESTRICT`** at the database level
  (the ORM cascade may still be used deliberately by an explicit purge).
- Community content (posts, comments, likes, bookmarks) is treated as
  **disposable UGC**: `CASCADE` on post deletion is acceptable. Authorship on a
  retained post should use **`SET NULL`** on nullable author references where
  possible, or app-level anonymization where the column is NOT NULL.
- Free-form message content that could contain PII should be considered for
  **anonymization** on account deletion rather than deletion, so the thread
  structure (and its evidentiary value) survives.

**Rationale:** dispute evidence must persist; community scaffolding need not.

---

## 10. Relationship policy matrix

Legend — **Null** = FK column nullable in the current model. **Approved policy**
is the target database/app behavior. **Current ORM** is the SQLAlchemy cascade on
the parent collection today. `⚠` marks a relationship where the current ORM
cascade **conflicts** with the approved retention policy.

### 10a. Parent = `users`

| Parent | Child | FK column | Null | Current ORM | Approved policy | Justification |
|---|---|---|---|---|---|---|
| users | bookings | user_id | Yes | none | RESTRICT | Financial history retained. |
| users | reviews | user_id | Yes | none | RESTRICT | Ratings/attribution retained. |
| users | trip_bookings | user_id | No | none | RESTRICT | Financial record. |
| users | trip_booking_reviews | user_id | No | none | RESTRICT | Reputation record. |
| users | trip_booking_payments | agency_confirmed_by_user_id, customer_confirmed_by_user_id | Yes | none | SET NULL | Keep payment record; clear actor. |
| users | trip_booking_timeline_events | actor_user_id | Yes | none | SET NULL | Keep audit event; clear actor. |
| users | trip_booking_checklist_items | completed_by_user_id | Yes | none | SET NULL | Keep item; clear actor. |
| users | moderation_logs | user_id, reporter_user_id, reviewed_by_user_id | Yes | none | SET NULL | Keep moderation audit. |
| users | agency_applications | reviewed_by_user_id | Yes | none | SET NULL | Keep application audit. |
| users | messages | sender_user_id | Yes | none | SET NULL | Keep message; clear sender. |
| users | trip_offer_messages | sender_user_id | Yes | none | SET NULL | Keep message. |
| users | auth_delivery_logs | user_id | Yes | none | SET NULL | Operational log retained. |
| users | user_sessions | user_id | No | all, delete-orphan | CASCADE | Disposable sessions. |
| users | notifications | user_id | No | all, delete-orphan | CASCADE | Disposable notifications. |
| users | favorites | user_id | No | all, delete-orphan | CASCADE | Disposable personal data. |
| users | conversations | user_id | No | all, delete-orphan | RESTRICT ⚠ | Dispute evidence retained; ORM cascade would delete threads. |
| users | community_posts / comments / likes / bookmarks | user_id | No | none | **UNRESOLVED** (see §12 #2) | Disposable UGC. Option A `CASCADE` needs only an FK rule (no nullability change) and deletes the author's posts plus their comments/likes/bookmarks everywhere. Option B retain + app-anonymize keeps the NOT NULL author columns; a DB-level `SET NULL` would first require making all four columns nullable. |
| users | agency_applications | user_id | No | none | RESTRICT | Business record. |
| users | trip_requests | user_id | No | none | RESTRICT | Business record. |
| users | trip_offers | created_by_user_id | No | none | RESTRICT | Business record. |
| users | trip_booking_documents | uploader_user_id | No | none | RESTRICT | Document provenance. |
| users | trip_offer_notifications | recipient_user_id | No | none | RESTRICT | Business record. |
| users | trip_booking_messages | sender_user_id | No | none | RESTRICT | Dispute evidence. |

### 10b. Parent = `agencies`

| Parent | Child | FK column | Null | Current ORM | Approved policy | Justification |
|---|---|---|---|---|---|---|
| agencies | users | agency_id | Yes | none | SET NULL | Staff accounts outlive the agency (matches current handler). |
| agencies | packages | agency_id | Yes | none | RESTRICT | Packages archived, never removed with agency. The model column is nullable today, so `RESTRICT` does not protect an agency from packages whose `agency_id` is `NULL`. Open decision: keep nullable or change to NOT NULL (§12 #6). |
| agencies | trip_bookings | agency_id | No | none | RESTRICT | Financial/contractual history. |
| agencies | trip_booking_reviews | agency_id | No | none | RESTRICT | Reputation history. |
| agencies | trip_offers | agency_id | No | none | RESTRICT | Business record. |
| agencies | trip_offer_messages | agency_id | No | none | RESTRICT | Dispute evidence. |
| agencies | trip_request_agency_matches | agency_id | No | none | RESTRICT | Match record. |
| agencies | conversations | agency_id | No | none | RESTRICT | Dispute evidence. |
| agencies | agency_availability | agency_id | No | all, delete-orphan | CASCADE | Operational, agency-owned. |
| agencies | agency_team_members | agency_id | No | all, delete-orphan | CASCADE | Operational, agency-owned. |
| agencies | agency_applications | agency_id | Yes | none | SET NULL | Audit record retained. |

### 10c. Parent = `packages`

| Parent | Child | FK column | Null | Current ORM | Approved policy | Justification |
|---|---|---|---|---|---|---|
| packages | bookings | package_id | Yes | none | RESTRICT | Financial history retained. |
| packages | reviews | package_id | Yes | none | RESTRICT | Ratings retained. |
| packages | package_status_logs | package_id | No | none | RESTRICT | Audit trail. |
| packages | favorites | package_id | No | none | CASCADE | Disposable bookmark. |
| packages | conversations | package_id | Yes | none | SET NULL | Conversation outlives package. |

### 10d. Parent = `bookings` (classic)

| Parent | Child | FK column | Null | Current ORM | Approved policy | Justification |
|---|---|---|---|---|---|---|
| bookings | *(none — leaf table)* | — | — | — | SOFT (app) | Prefer status-based cancellation over hard delete. |

### 10e. Parent = `trip_requests` / `trip_offers`

| Parent | Child | FK column | Null | Current ORM | Approved policy | Justification |
|---|---|---|---|---|---|---|
| trip_requests | trip_request_agency_matches | trip_request_id | No | all, delete-orphan | CASCADE | Matching scaffolding. |
| trip_requests | trip_offers | trip_request_id | No | all, delete-orphan | RESTRICT ⚠ | Offers must not vanish silently. |
| trip_requests | trip_bookings | trip_request_id | No | **none** | RESTRICT | Financial record. |
| trip_requests | trip_booking_reviews | trip_request_id | No | **none** | RESTRICT | Reputation record. |
| trip_requests | trip_offer_messages | trip_request_id | No | **none** | RESTRICT | Dispute evidence. |
| trip_requests | offer_comparisons | trip_request_id | No | **none** | RESTRICT | Comparison metadata. |
| trip_requests | trip_offer_notifications | trip_request_id | Yes | none | SET NULL | Low value; nullable. |
| trip_offers | trip_offer_messages | trip_offer_id | Yes | all, delete-orphan | SET NULL ⚠ | Keep message; current ORM `delete-orphan` cascade contradicts this and would delete it. |
| trip_offers | trip_offer_notifications | trip_offer_id | Yes | none | SET NULL | Nullable, low value. |
| trip_offers | trip_bookings | trip_offer_id | No | all, delete-orphan | RESTRICT ⚠ | A booking must not cascade away. |
| trip_offers | offer_comparisons | trip_offer_id | No | **none** | RESTRICT | NOT NULL / unique. |

### 10f. Parent = `trip_bookings`

| Parent | Child | FK column | Null | Current ORM | Approved policy | Justification |
|---|---|---|---|---|---|---|
| trip_bookings | trip_booking_timeline_events | booking_id | No | all, delete-orphan | RESTRICT ⚠ | Audit trail. |
| trip_bookings | trip_booking_documents | booking_id | No | all, delete-orphan | RESTRICT ⚠ | Document provenance. |
| trip_bookings | trip_booking_payments | booking_id | No | all, delete-orphan | RESTRICT ⚠ | Financial record. |
| trip_bookings | trip_booking_checklist_items | booking_id | No | all, delete-orphan | RESTRICT ⚠ | Operational record. |
| trip_bookings | trip_booking_messages | booking_id | No | all, delete-orphan | RESTRICT ⚠ | Dispute evidence. |
| trip_bookings | trip_booking_reviews | booking_id | No | all, delete-orphan | RESTRICT ⚠ | Reputation record. |

### 10g. Parent = `conversations` / `community_posts`

| Parent | Child | FK column | Null | Current ORM | Approved policy | Justification |
|---|---|---|---|---|---|---|
| conversations | messages | conversation_id | No | all, delete-orphan | RESTRICT ⚠ (archive at app) | Dispute evidence retained. |
| community_posts | community_comments | post_id | No | all, delete-orphan | CASCADE | Disposable UGC. |
| community_posts | community_post_likes | post_id | No | all, delete-orphan | CASCADE | Disposable UGC. |
| community_posts | community_post_bookmarks | post_id | No | all, delete-orphan | CASCADE | Disposable UGC. |

> The `⚠` relationships are the ones whose **current ORM cascade contradicts the
> approved retention policy**. There are **eleven** such relationships:
> `User.conversations`, `Conversation.messages`, `TripRequest.offers`,
> `TripOffer.booking`, `TripOffer.messages`, and the six `TripBooking` child
> collections (`timeline_events`, `documents`, `payments`, `checklist_items`,
> `messages`, `review`). They must be reviewed and aligned when the DB-level
> policy is implemented (§11, §12).

---

## 11. ORM cascade vs database constraint

These are two independent mechanisms and must not be treated as equivalent:

- **ORM cascade** (`cascade="all, delete-orphan"`) is a *client-side* instruction.
  SQLAlchemy issues explicit child `DELETE`s only for children it has **loaded**.
  It says nothing about rows loaded elsewhere, and it does nothing at the database
  level.
- **Database `ON DELETE`** is enforced by the *server* for every deleter,
  regardless of whether the ORM loaded the child rows.

**Consequences of the current state**

- Because no `ondelete` is declared, a parent delete in PostgreSQL is governed by
  the default `NO ACTION`: a delete is **blocked** while referencing rows exist.
  An ORM cascade therefore only "helps" for children the session happened to load.
- In the **SQLite** test environment, foreign-key enforcement is **off by default**
  (`PRAGMA foreign_keys` defaults to 0 and is not enabled per connection), so
  violations that would occur in PostgreSQL are not observed by the current suite.
- An `all, delete-orphan` ORM cascade is **not** evidence that the DB should use
  `ON DELETE CASCADE`. Several cascaded children in this schema are exactly the
  records that must be retained (payments, documents, timeline, messages, reviews).

**Conflict inventory — 11 relationships.** Each of the following ORM
`cascade="all, delete-orphan"` collections contradicts the approved retention
rule and is marked `⚠` in §10:

1. `User.conversations` → `conversations.user_id` (ORM deletes; approved rule `RESTRICT`).
2. `Conversation.messages` → `messages.conversation_id` (ORM deletes; approved rule `RESTRICT`).
3. `TripRequest.offers` → `trip_offers.trip_request_id` (ORM deletes; approved rule `RESTRICT`).
4. `TripOffer.booking` → `trip_bookings.trip_offer_id` (ORM deletes; approved rule `RESTRICT`).
5. `TripOffer.messages` → `trip_offer_messages.trip_offer_id` (ORM deletes; approved rule `SET NULL`).
6. `TripBooking.timeline_events` → `trip_booking_timeline_events.booking_id` (ORM deletes; approved rule `RESTRICT`).
7. `TripBooking.documents` → `trip_booking_documents.booking_id` (ORM deletes; approved rule `RESTRICT`).
8. `TripBooking.payments` → `trip_booking_payments.booking_id` (ORM deletes; approved rule `RESTRICT`).
9. `TripBooking.checklist_items` → `trip_booking_checklist_items.booking_id` (ORM deletes; approved rule `RESTRICT`).
10. `TripBooking.messages` → `trip_booking_messages.booking_id` (ORM deletes; approved rule `RESTRICT`).
11. `TripBooking.review` → `trip_booking_reviews.booking_id` (ORM deletes; approved rule `RESTRICT`).

**Approved stance:** the database constraint is the authoritative statement of
retention policy; the ORM cascade should be reduced or aligned so it does not
silently contradict it. Where the approved policy is `RESTRICT`, the application
must perform any required cleanup explicitly before deleting the parent.

---

## 12. Future migration and testing requirements

**Migration**

- A dedicated Alembic revision (next in the linear chain) that adds the approved
  `ON DELETE` behavior per relationship. It must not modify `0001`–`0006`.
- Pre-flight **orphan detection**: abort (or log counts) if referencing rows point
  at missing parents, before constraints are added. No row values are read; counts only.
- Use `NOT VALID` + `VALIDATE CONSTRAINT` (PostgreSQL) to avoid long locks on
  large financial tables, consistent with the lock-safety stance of revision `0004`.
- SQLite cannot `ALTER TABLE ... ADD CONSTRAINT`; the revision must be
  dialect-aware (PostgreSQL-only DDL), matching the branching pattern in `0005`.
- Multiple cascade paths and the `trip_offer ↔ trip_booking` `back_populates`
  pair must be re-checked before enabling any `CASCADE` in that subgraph.

**Application changes required first** (so a new constraint cannot break a live endpoint)

- `delete_package` (`backend/app/routers/packages.py`) — refuse or soft-delete when
  history-critical children exist.
- `delete_trip_request` (`backend/app/routers/trip_marketplace.py`) — soft-delete /
  archive, and handle request/offer-scoped children explicitly.
- `delete_booking` (`backend/app/routers/bookings.py`) — prefer soft delete.
- Display/serialization paths must tolerate null actors, uploaders and confirmers
  (render a neutral placeholder).

**Tests required**

- A foreign-key-enabled harness (PostgreSQL, or SQLite with `PRAGMA foreign_keys=ON`)
  so delete behavior is observable at all.
- `RESTRICT` enforcement: deleting a parent with children is blocked; children remain.
- `SET NULL`: purging a referenced row nulls the FK and preserves the record.
- `CASCADE`: only the intended disposable children are removed.
- Soft-delete / anonymization: user and agency "deletion" removes no
  history-critical row and scrubs PII.

**Unresolved decisions (not guessed here — require explicit sign-off)**

1. **Production FK coverage is unverified.** It is not claimed anywhere in this
   document that production PostgreSQL already enforces these foreign keys, or
   with which delete behavior. **Production PostgreSQL inspection is still pending.**
2. Whether community content (posts/comments) should be **cascaded** with the
   author or **anonymized and retained** (affects NOT NULL author columns).
   **Provisionally decided — see P-2 below.**
3. Whether classic `Booking` loses hard-delete entirely in favour of soft delete,
   or retains an admin-only hard delete for leaf rows.
4. Exact **retention periods** for financial, message and audit records, and who
   is authorised to run a permanent-delete purge (§12 "explicitly controlled operation").
   **Provisionally decided — see P-4 below.** The specific periods and the authorising
   role remain explicitly unresolved and are **not** guessed here.
5. Whether the ORM cascades marked `⚠` should be removed, or merely supplemented
   by DB constraints.
6. **`packages.agency_id` nullability.** The model column is nullable today, while
   an earlier draft of this document described it as NOT NULL. Keep it nullable
   (accepting that `RESTRICT` does not protect an agency from packages whose
   `agency_id` is `NULL`) or change it to NOT NULL via a separate schema migration.
   **Unresolved.**
7. **`TripOffer.messages` ORM reconciliation.** Whether to change the
   `cascade="all, delete-orphan"` collection, keep the DB `SET NULL` rule and rely
   on application cleanup, or revisit the retention policy for
   `trip_offer_messages`. **Unresolved.**

### Provisional decisions

> **Status: PROVISIONAL (recorded 2026-12-16).** The two decisions below express
> TourPie's agreed *safety direction* and are recorded so dependent work can be
> planned. They are **not final**: each remains subject to formal sign-off by the
> business/legal owners named against it, and may still change. Nothing here
> authorises cascade deletion of retained content, invents retention periods,
> implements a purge, or changes any code, model or database constraint.

**P-2 — Community author retention.** *(owner approval required: Product + Legal)*

- Community **posts, comments and discussion history are preserved** when an
  account is deleted.
- **Personal author information is anonymized** (identifying fields scrubbed)
  rather than removed.
- **Do not cascade-delete community content because of user deletion.**
- **Basis.** Aligns with approved principles 1 (soft delete / anonymization, not
  routine hard delete) and 2 (UGC discussion history is not disposable
  scaffolding). The author user row is retained in anonymized form, so the NOT
  NULL author columns stay valid — **no schema change is required**.
- **Implementation impact.** None at the database layer; the existing
  anonymize-not-delete account flow already satisfies this. If a genuine hard
  purge is ever approved, it must run as an explicit, separately authorised
  operation under **P-4** — never as an ORM cascade.

**P-4 — Retention and purge.** *(owner approval required: Legal/Compliance + Product owner — mandatory)*

- **Preserve historical, financial, booking, message and audit records by
  default.**
- **Do not invent retention periods.**
- **Do not implement automatic permanent purge** until retention periods and the
  purge authority are approved by the appropriate business/legal owners.
- **Applicable legal deletion obligations are an explicit exception** that
  requires review before action; they are not auto-applied and are routed through
  the approved process.
- **Basis.** Reinforces approved principle 8 (permanent deletion is a separate,
  explicitly controlled operation) and principle 2 (history must not disappear
  through automatic cascade deletion).
- **Implementation impact.** None until approved — no purge routine, no retention
  schedule, and no purge/audit columns are created by this decision.

---

## Out of scope / not performed

- No production database connection opened; no migrations created or executed.
- No models, routers, utilities, tests or migrations modified.
- No `ondelete`/`onupdate` added and no ORM cascade changed.
- No commit or push performed as part of this step.
