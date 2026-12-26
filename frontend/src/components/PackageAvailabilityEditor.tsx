"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { api, PackageAvailabilityEntry } from "@/lib/api";
import { useLanguage } from "@/context/LanguageContext";

/** Number of days, starting today, shown in the editor window. */
const WINDOW_DAYS = 30;

type DraftRow = {
  date: string;
  isBlocked: boolean;
  /** Raw capacity input; an empty string means "no override". */
  capacity: string;
  /** Whether the row already exists on the server (enables Delete). */
  persisted: boolean;
};

function toIsoDate(d: Date): string {
  return d.toISOString().slice(0, 10);
}

function buildWindow(): string[] {
  const start = new Date();
  start.setUTCHours(0, 0, 0, 0);
  const days: string[] = [];
  for (let i = 0; i < WINDOW_DAYS; i += 1) {
    const d = new Date(start);
    d.setUTCDate(start.getUTCDate() + i);
    days.push(toIsoDate(d));
  }
  return days;
}

function emptyRow(date: string): DraftRow {
  return { date, isBlocked: false, capacity: "", persisted: false };
}

/**
 * Package-specific availability editor.
 *
 * Manages a single package's per-date operational availability
 * (`PackageAvailability`) -- deliberately separate from the agency-wide
 * calendar. Dates can be blocked/unblocked, a per-day capacity override can be
 * set, and each row can be saved or, once persisted, deleted.
 */
export default function PackageAvailabilityEditor({
  isOpen,
  onClose,
  packageId,
  packageTitle,
}: {
  isOpen: boolean;
  onClose: () => void;
  packageId: number;
  packageTitle: string;
}) {
  const { t } = useLanguage();
  const days = useMemo(buildWindow, []);

  const [rows, setRows] = useState<Record<string, DraftRow>>({});
  const [loading, setLoading] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [errorDetail, setErrorDetail] = useState("");
  const [notice, setNotice] = useState<{ type: "success" | "error"; message: string } | null>(null);
  const [busyDate, setBusyDate] = useState<string | null>(null);

  const applyEntries = useCallback((entries: PackageAvailabilityEntry[]) => {
    const next: Record<string, DraftRow> = {};
    for (const entry of entries) {
      const key = String(entry.date).slice(0, 10);
      next[key] = {
        date: key,
        isBlocked: Boolean(entry.is_blocked),
        capacity: entry.capacity_override == null ? "" : String(entry.capacity_override),
        persisted: true,
      };
    }
    setRows(next);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadFailed(false);
    setErrorDetail("");
    try {
      const entries = await api.packages.getAvailability(packageId, days[0], days[days.length - 1]);
      applyEntries(entries || []);
    } catch (err) {
      setRows({});
      setLoadFailed(true);
      setErrorDetail(err instanceof Error && err.message ? err.message : "");
    } finally {
      setLoading(false);
    }
  }, [applyEntries, days, packageId]);

  useEffect(() => {
    if (!isOpen) return;
    setNotice(null);
    void load();
  }, [isOpen, load]);

  const rowFor = (date: string): DraftRow => rows[date] ?? emptyRow(date);

  const patchRow = (date: string, patch: Partial<DraftRow>) => {
    setRows((prev) => {
      const base = prev[date] ?? emptyRow(date);
      return { ...prev, [date]: { ...base, ...patch } };
    });
  };

  const save = async (date: string) => {
    const row = rowFor(date);
    const trimmed = row.capacity.trim();
    const capacity = trimmed === "" ? null : Number(trimmed);
    if (capacity !== null && (!Number.isFinite(capacity) || capacity < 0)) {
      setNotice({ type: "error", message: t("agency_package_availability_save_failed") });
      return;
    }
    setBusyDate(date);
    setNotice(null);
    try {
      const saved = await api.packages.upsertAvailability(packageId, date, row.isBlocked, capacity);
      const key = String(saved.date).slice(0, 10);
      setRows((prev) => ({
        ...prev,
        [key]: {
          date: key,
          isBlocked: Boolean(saved.is_blocked),
          capacity: saved.capacity_override == null ? "" : String(saved.capacity_override),
          persisted: true,
        },
      }));
      setNotice({ type: "success", message: t("agency_package_availability_saved") });
    } catch (err) {
      setNotice({
        type: "error",
        message:
          err instanceof Error && err.message
            ? err.message
            : t("agency_package_availability_save_failed"),
      });
    } finally {
      setBusyDate(null);
    }
  };

  const remove = async (date: string) => {
    setBusyDate(date);
    setNotice(null);
    try {
      await api.packages.deleteAvailability(packageId, date);
      setRows((prev) => {
        const next = { ...prev };
        delete next[date];
        return next;
      });
      setNotice({ type: "success", message: t("agency_package_availability_deleted") });
    } catch (err) {
      setNotice({
        type: "error",
        message:
          err instanceof Error && err.message
            ? err.message
            : t("agency_package_availability_delete_failed"),
      });
    } finally {
      setBusyDate(null);
    }
  };

  if (!isOpen) return null;

  return (
    <div
      className="fixed inset-0 z-[130] bg-black/40 backdrop-blur-sm flex items-center justify-center p-4"
      role="dialog"
      aria-label={t("agency_package_availability_title")}
    >
      <div className="w-full max-w-3xl bg-white rounded-[2.5rem] shadow-xl max-h-[90vh] overflow-hidden flex flex-col">
        <div className="flex items-start justify-between gap-4 p-6 border-b border-gray-100">
          <div>
            <div className="text-xl font-black text-gray-900">
              {t("agency_package_availability_title")}
            </div>
            <div className="text-sm font-bold text-gray-400 mt-1">
              {packageTitle} · {t("agency_package_availability_subtitle")}
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="text-gray-400 hover:text-gray-700 font-black px-3 py-2"
            aria-label={t("agency_package_availability_close")}
          >
            ✕
          </button>
        </div>

        {notice ? (
          <div
            role="status"
            className={`mx-6 mt-4 rounded-2xl px-5 py-3 text-sm font-black border ${
              notice.type === "success"
                ? "bg-green-50 border-green-100 text-green-900"
                : "bg-red-50 border-red-100 text-red-900"
            }`}
          >
            {notice.message}
          </div>
        ) : null}

        <div className="flex-1 overflow-y-auto p-6">
          {loading ? (
            <div className="p-10 text-center font-bold text-gray-500">{t("common_loading")}</div>
          ) : loadFailed ? (
            <div className="p-10 text-center font-bold text-red-600">
              {errorDetail || t("agency_package_availability_load_failed")}
            </div>
          ) : (
            <table className="w-full text-left border-collapse">
              <thead>
                <tr className="bg-gray-50/50">
                  <th className="px-4 py-4 text-xs font-black text-gray-400 uppercase tracking-widest">
                    {t("agency_package_availability_th_date")}
                  </th>
                  <th className="px-4 py-4 text-xs font-black text-gray-400 uppercase tracking-widest">
                    {t("agency_package_availability_th_blocked")}
                  </th>
                  <th className="px-4 py-4 text-xs font-black text-gray-400 uppercase tracking-widest">
                    {t("agency_package_availability_th_capacity")}
                  </th>
                  <th className="px-4 py-4 text-xs font-black text-gray-400 uppercase tracking-widest text-right">
                    {t("admin_table_actions")}
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-50">
                {days.map((date) => {
                  const row = rowFor(date);
                  const busy = busyDate === date;
                  return (
                    <tr key={date} className="hover:bg-gray-50/30 transition-colors">
                      <td className="px-4 py-4 text-gray-900 font-black whitespace-nowrap">{date}</td>
                      <td className="px-4 py-4">
                        <label className="inline-flex items-center gap-3 font-bold text-gray-700">
                          <input
                            type="checkbox"
                            checked={row.isBlocked}
                            onChange={(ev) => patchRow(date, { isBlocked: ev.target.checked })}
                            aria-label={`${t("agency_package_availability_th_blocked")} ${date}`}
                            className="h-5 w-5"
                          />
                          {row.isBlocked ? t("common_yes") : t("common_no")}
                        </label>
                      </td>
                      <td className="px-4 py-4">
                        <input
                          type="number"
                          min={0}
                          value={row.capacity}
                          onChange={(ev) => patchRow(date, { capacity: ev.target.value })}
                          aria-label={`${t("agency_package_availability_th_capacity")} ${date}`}
                          className="w-36 bg-white border border-gray-200 rounded-2xl px-4 py-2 font-black text-gray-900"
                        />
                      </td>
                      <td className="px-4 py-4 text-right">
                        <div className="flex justify-end gap-2">
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void save(date)}
                            className="text-sm font-black text-blue-600 hover:text-blue-700 transition-colors py-2 px-4 rounded-xl hover:bg-blue-50 disabled:opacity-60 disabled:cursor-not-allowed"
                          >
                            {t("agency_package_availability_save")}
                          </button>
                          {row.persisted ? (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() => void remove(date)}
                              className="text-sm font-black text-gray-400 hover:text-red-500 transition-colors py-2 px-4 rounded-xl hover:bg-red-50 disabled:opacity-60 disabled:cursor-not-allowed"
                            >
                              {t("agency_package_availability_delete")}
                            </button>
                          ) : null}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>

        <div className="p-6 border-t border-gray-100 flex justify-end">
          <button
            type="button"
            onClick={onClose}
            className="bg-gray-900 hover:bg-blue-600 text-white font-black py-3 px-6 rounded-2xl transition"
          >
            {t("agency_package_availability_close")}
          </button>
        </div>
      </div>
    </div>
  );
}
