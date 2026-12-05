// Canonical agency lifecycle statuses, mirrored from the backend
// ``models.AgencyStatus``. The frontend only uses these to *present* the right
// experience; the backend database remains the authorization authority.

import { isAuthErrorMessage } from "@/lib/api";

export type CanonicalAgencyStatus = "pending" | "active" | "rejected" | "suspended" | "deleted";

const CANONICAL_AGENCY_STATUSES: readonly CanonicalAgencyStatus[] = [
  "pending",
  "active",
  "rejected",
  "suspended",
  "deleted",
];

// Status pages that live under the ``/agency`` route group. Kept in one place so
// the layout can recognise them and the pages never have to fight the layout.
const AGENCY_STATUS_PAGE_PREFIXES: readonly string[] = [
  "/agency/pending-review",
  "/agency/rejected",
  "/agency/suspended",
  "/agency/deleted",
];

/**
 * Normalize a raw (possibly stale or unknown) ``agency_status`` value.
 * Returns ``null`` for missing / unknown values so callers fail closed.
 */
export function normalizeAgencyStatus(value: unknown): CanonicalAgencyStatus | null {
  if (typeof value !== "string") return null;
  const normalized = value.trim().toLowerCase();
  return (CANONICAL_AGENCY_STATUSES as readonly string[]).includes(normalized)
    ? (normalized as CanonicalAgencyStatus)
    : null;
}

/**
 * The single route an agency account should be shown for a given status.
 * Non-active and unknown statuses never map to the operational dashboard.
 */
export function agencyStatusRoute(status: CanonicalAgencyStatus | null): string {
  switch (status) {
    case "active":
      return "/agency";
    case "rejected":
      return "/agency/rejected";
    case "suspended":
      return "/agency/suspended";
    case "deleted":
      return "/agency/deleted";
    case "pending":
    default:
      return "/agency/pending-review";
  }
}

/** Whether a pathname is one of the dedicated agency status pages. */
export function isAgencyStatusPage(pathname: string): boolean {
  return AGENCY_STATUS_PAGE_PREFIXES.some((prefix) => pathname.startsWith(prefix));
}

/**
 * Exact backend signals that *definitively* mean the agency account is gone:
 * the ban enforced by ``delete_agency`` (403 ``"Account restricted"``) and a
 * missing agency record (404 ``"Agency not found"``). These are the only
 * failures that may be shown as the terminal ``/agency/deleted`` experience.
 */
const DEFINITIVE_DELETED_MESSAGES: readonly string[] = [
  "account restricted",
  "agency not found",
];

export type AgencyAccessFailure = "auth" | "deleted" | "transient";

/**
 * Classify a failure raised while resolving the live agency status.
 *
 * - ``auth``      — the session is invalid/expired; the login flow applies.
 * - ``deleted``   — a definitive, terminal deleted/deactivated signal.
 * - ``transient`` — anything else (5xx, network error, timeout, malformed
 *                   response). The account status is simply unknown right now
 *                   and must never be presented as deletion.
 */
export function classifyAgencyAccessError(message: string): AgencyAccessFailure {
  if (isAuthErrorMessage(message)) return "auth";
  const normalized = (message || "").trim().toLowerCase();
  return DEFINITIVE_DELETED_MESSAGES.includes(normalized) ? "deleted" : "transient";
}
