"use client";

import { ReactNode, useEffect, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import Logo from "@/components/Logo";
import { api, broadcastLogout, clearSessionToken, getStoredTokenPayload, markSessionExpired } from "@/lib/api";
import { agencyStatusRoute, classifyAgencyAccessError, isAgencyStatusPage, normalizeAgencyStatus } from "@/lib/agencyStatus";
import { useLanguage } from "@/context/LanguageContext";

// Terminal "account unavailable" route. Reached only on a *definitive* deleted
// signal, never on a temporary failure.
const DELETED_ROUTE = "/agency/deleted";

export default function AgencyLayout({ children }: { children: ReactNode }) {
  const { t } = useLanguage();
  const pathname = usePathname();
  const router = useRouter();
  const [ready, setReady] = useState(false);
  // Set when the live agency status could not be verified because of a
  // temporary failure (5xx, network, timeout, malformed response). The account
  // status is unknown, so no deleted/rejected/suspended claim may be shown.
  const [statusUnverified, setStatusUnverified] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    void (async () => {
      setStatusUnverified(false);
      const debugRedirects = process.env.NEXT_PUBLIC_DEBUG_REDIRECTS === "1";
      const payload = getStoredTokenPayload();
      const role = typeof payload?.role === "string" ? payload.role : null;
      const onRegisterPage = pathname.startsWith("/agency/register");

      if (role !== "agency") {
        // Non-agency callers: only guests may reach the registration form.
        if (onRegisterPage && !role) {
          if (debugRedirects) console.warn("[agency/layout] allow", { pathname, reason: "guest_register" });
          setReady(true);
          return;
        }
        if (role === "admin") {
          router.replace("/admin");
          return;
        }
        if (role === "user") {
          router.replace("/dashboard");
          return;
        }
        if (debugRedirects) console.warn("[agency/layout] redirect", { from: pathname, to: "/login" });
        router.replace("/login");
        return;
      }

      // Agency role: the JWT ``agency_status`` claim is NOT an authorization
      // source and can be stale after an admin changes the agency's status. The
      // backend stays authoritative, so the live status is re-resolved on every
      // agency navigation and used for all routing decisions.
      let liveStatus = null as ReturnType<typeof normalizeAgencyStatus>;
      try {
        const me = await api.auth.me();
        if (me?.role !== "agency") {
          await clearSessionToken();
          if (debugRedirects) console.warn("[agency/layout] redirect", { from: pathname, to: "/login", reason: "role_mismatch" });
          router.replace("/login");
          return;
        }
        const mine = await api.agencies.getMine();
        liveStatus = normalizeAgencyStatus(mine?.status);
      } catch (error) {
        const message = error instanceof Error ? error.message : "";
        const failure = classifyAgencyAccessError(message);
        if (failure === "auth") {
          markSessionExpired("auth");
          broadcastLogout("auth");
          await clearSessionToken();
          if (debugRedirects) console.warn("[agency/layout] redirect", { from: pathname, to: "/login?reason=session_expired", reason: "auth" });
          router.replace("/login?reason=session_expired");
          return;
        }
        if (failure === "deleted") {
          // Definitive terminal signal (banned account / missing agency record):
          // show the account-unavailable experience and let it render.
          if (pathname !== DELETED_ROUTE) {
            if (debugRedirects) console.warn("[agency/layout] redirect", { from: pathname, to: DELETED_ROUTE, reason: "deleted", message });
            router.replace(DELETED_ROUTE);
            return;
          }
          setReady(true);
          return;
        }
        // Transient failure: the status is unknown, not deleted. Present a
        // retryable state instead of the terminal experience.
        if (debugRedirects) console.warn("[agency/layout] status-unverified", { from: pathname, message });
        setStatusUnverified(true);
        setReady(true);
        return;
      }

      const target = agencyStatusRoute(liveStatus);

      if (liveStatus === "active") {
        // Normal operational access — any /agency path except the status pages
        // and the registration form.
        if (onRegisterPage || isAgencyStatusPage(pathname)) {
          if (debugRedirects) console.warn("[agency/layout] redirect", { from: pathname, to: "/agency", reason: "active_status" });
          router.replace("/agency");
          return;
        }
        setReady(true);
        return;
      }

      // Pending / rejected / suspended / deleted / unknown: only the matching
      // status page may render — never the dashboard.
      if (onRegisterPage || pathname !== target) {
        if (debugRedirects) console.warn("[agency/layout] redirect", { from: pathname, to: target, liveStatus });
        router.replace(target);
        return;
      }
      setReady(true);
    })();
  }, [pathname, router, attempt]);

  const retryStatusCheck = () => {
    // Re-resolve from the live backend; no JWT claim is trusted. Retriggering
    // the effect is user-driven only, so there are no automatic retry loops.
    setStatusUnverified(false);
    setReady(false);
    setAttempt((n) => n + 1);
  };

  if (statusUnverified) {
    return (
      <div className="min-h-screen bg-gray-50">
        <div className="max-w-2xl mx-auto px-4 py-10">
          <div className="flex items-center justify-between mb-10">
            <Logo />
            <Link href="/" className="text-sm font-bold text-gray-700 hover:text-blue-600">
              {t("agency_register_back_home")}
            </Link>
          </div>

          <div className="bg-white rounded-[2.5rem] border border-gray-100 shadow-sm p-8">
            <h1 className="text-3xl font-black text-gray-900 mb-2">{t("agency_status_error_title")}</h1>
            <p className="text-gray-500 font-medium mb-6">{t("agency_status_error_subtitle")}</p>
            <div className="bg-amber-50 border border-amber-100 rounded-2xl p-6 text-amber-800 font-bold">
              {t("agency_status_error_note")}
            </div>

            <div className="mt-8 flex flex-col sm:flex-row gap-3">
              <button
                type="button"
                onClick={retryStatusCheck}
                className="flex-1 bg-blue-600 hover:bg-blue-700 text-white font-bold py-4 rounded-2xl transition duration-200 shadow-lg shadow-blue-100"
              >
                {t("agency_status_error_retry")}
              </button>
              <button
                type="button"
                onClick={() => {
                  void (async () => {
                    await clearSessionToken();
                    router.replace("/login");
                  })();
                }}
                className="flex-1 bg-white border border-gray-200 hover:border-gray-300 text-gray-900 font-bold py-4 rounded-2xl transition duration-200"
              >
                {t("nav_logout")}
              </button>
            </div>
          </div>
        </div>
      </div>
    );
  }

  if (!ready) {
    return (
      <div className="min-h-screen bg-gray-50 flex items-center justify-center">
        <div className="text-sm font-bold text-gray-500">{t("common_loading")}</div>
      </div>
    );
  }

  return children;
}
