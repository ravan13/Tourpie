"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import Logo from "@/components/Logo";
import { clearSessionToken } from "@/lib/api";
import { useLanguage } from "@/context/LanguageContext";

// Terminal state. Routing for this page is owned by `agency/layout.tsx`: a
// deleted (or otherwise unavailable) agency never reaches the dashboard, and a
// stale "active" claim cannot restore access — the backend ban stays in effect.
export default function AgencyDeletedPage() {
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
          <h1 className="text-3xl font-black text-gray-900 mb-2">{t("agency_deleted_title")}</h1>
          <p className="text-gray-500 font-medium mb-6">{t("agency_deleted_subtitle")}</p>
          <div className="bg-slate-100 border border-slate-200 rounded-2xl p-6 text-slate-700 font-bold">
            {t("agency_deleted_note")}
          </div>

          <div className="mt-8 flex flex-col sm:flex-row gap-3">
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
