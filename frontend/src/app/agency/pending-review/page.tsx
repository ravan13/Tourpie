"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import Logo from "@/components/Logo";
import { clearSessionToken } from "@/lib/api";
import { useLanguage } from "@/context/LanguageContext";

// Routing for this page (including redirecting active / rejected / suspended /
// deleted agencies away) is owned by `agency/layout.tsx`, which resolves the
// live agency status. This page only presents the pending-review experience.
export default function AgencyPendingReviewPage() {
  const { t } = useLanguage();
  const router = useRouter();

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
          <h1 className="text-3xl font-black text-gray-900 mb-2">{t("agency_pending_title")}</h1>
          <p className="text-gray-500 font-medium mb-6">{t("agency_pending_subtitle")}</p>
          <div className="bg-gray-50 border border-gray-100 rounded-2xl p-6 text-gray-700 font-medium">
            {t("agency_pending_note")}
          </div>

          <div className="mt-8 flex flex-col sm:flex-row gap-3">
            <Link
              href="/agency/register"
              prefetch={false}
              className="flex-1 bg-white border border-gray-200 hover:border-gray-300 text-gray-900 font-bold py-4 rounded-2xl transition duration-200 text-center"
            >
              {t("agency_pending_update")}
            </Link>
            <button
              type="button"
              onClick={() => {
                void (async () => {
                  await clearSessionToken();
                  router.replace("/login");
                })();
              }}
              className="flex-1 bg-blue-600 hover:bg-blue-700 text-white font-bold py-4 rounded-2xl transition duration-200 shadow-lg shadow-blue-100"
            >
              {t("nav_logout")}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
