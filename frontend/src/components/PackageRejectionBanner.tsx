"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { useLanguage } from "@/context/LanguageContext";

/**
 * Loads and renders a package's latest rejection reason.
 *
 * The reason is fetched from the ownership-protected
 * ``GET /packages/{id}/moderation`` endpoint rather than the shared public
 * ``Package`` payload, so a rejection reason is never carried on list/search
 * responses.
 */
export default function PackageRejectionBanner({ packageId }: { packageId: number }) {
  const { t } = useLanguage();
  const [state, setState] = useState<{ loading: boolean; reason: string | null }>({
    loading: true,
    reason: null,
  });

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const info = await api.packages.getModeration(packageId);
        if (!active) return;
        setState({ loading: false, reason: info?.rejection_reason ?? null });
      } catch {
        if (!active) return;
        setState({ loading: false, reason: null });
      }
    })();
    return () => {
      active = false;
    };
  }, [packageId]);

  if (state.loading) {
    return <div className="text-xs font-bold text-gray-400 normal-case">{t("common_loading")}</div>;
  }

  return (
    <div className="text-xs font-bold text-red-600 normal-case">
      <span className="font-black">{t("agency_packages_rejection_reason")}: </span>
      {state.reason ? state.reason : t("agency_packages_rejection_reason_missing")}
    </div>
  );
}
