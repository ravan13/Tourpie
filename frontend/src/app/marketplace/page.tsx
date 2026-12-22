"use client";

import Image from "next/image";
import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import { api, getStoredToken } from "@/lib/api";
import { useLanguage } from "@/context/LanguageContext";
import { useSearchParams } from "next/navigation";
import {
  MarketplaceAgency,
  MarketplacePackage,
  buildAgencyMap,
  buildCompanySummaries,
  buildRankingMap,
  getAgencyDisplayDescription,
  getAgencyDisplayName,
  getAgencyLogoUrl,
  getAgencyInitials,
  getDiscountedPackagePrice,
  getPackageAvailableDateRanges,
  getPackageDisplayCountry,
  getPackageDisplayDestination,
  getPackageDisplayDescription,
  getPackageDisplayTitle,
  getPackageIncludedServices,
  getPackagePopularityScore,
  getPackagePrimaryImage,
  getPackageRating,
  getPackageReviewCount,
  matchesDateAvailability,
  matchesDestination,
} from "@/lib/marketplace";

type SortValue =
  | "alpha_asc"
  | "alpha_desc"
  | "price_asc"
  | "price_desc"
  | "popular"
  | "rating"
  | "newest";

function toLower(value?: string | null) {
  return (value || "").trim().toLowerCase();
}

function toCategoryKey(category: string) {
  const slug = category
    .trim()
    .toLowerCase()
    .replace(/\+/g, "plus")
    .replace(/&/g, "and")
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
  return `marketplace_category_${slug}`;
}

function matchesQuery(pkg: MarketplacePackage, query: string, language: Parameters<typeof getPackageDisplayTitle>[1]) {
  if (!query.trim()) return true;
  const q = toLower(query);
  return toLower(getPackageDisplayTitle(pkg, language)).includes(q);
}

function getDiscountPercent(pkg: MarketplacePackage) {
  const originalPrice = getDiscountedPackagePrice(pkg);
  if (!originalPrice || originalPrice <= pkg.price) return null;
  const percent = Math.round(((originalPrice - pkg.price) / originalPrice) * 100);
  return Number.isFinite(percent) && percent > 0 ? percent : null;
}

const fieldClass =
  "w-full rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3 font-semibold text-slate-900 outline-none transition focus:border-[#022A6B] focus:bg-white";
const fieldLabelClass = "mb-2 block text-xs font-black uppercase tracking-[0.22em] text-slate-400";
const PACKAGE_PAGE_SIZE = 12;

export default function MarketplacePage() {
  const { t, language, formatPackageMoney, getPackagePriceAmount, formatCurrency } = useLanguage();
  const searchParams = useSearchParams();
  const [loading, setLoading] = useState(true);
  const [packagesError, setPackagesError] = useState(false);
  const [agenciesError, setAgenciesError] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);
  const [packages, setPackages] = useState<MarketplacePackage[]>([]);
  const [agencies, setAgencies] = useState<MarketplaceAgency[]>([]);
  const [trendingIds, setTrendingIds] = useState<Map<number, number>>(new Map());
  const [topRatedIds, setTopRatedIds] = useState<Map<number, number>>(new Map());
  const [favorites, setFavorites] = useState<Set<number>>(() => {
    if (typeof window === "undefined") return new Set<number>();
    try {
      const raw = localStorage.getItem("favorites");
      const ids = raw ? (JSON.parse(raw) as number[]) : [];
      return new Set(ids.filter((id) => typeof id === "number"));
    } catch {
      return new Set<number>();
    }
  });

  const [search, setSearch] = useState("");
  const [destination, setDestination] = useState("");
  const [company, setCompany] = useState("");
  const [category, setCategory] = useState("");
  const [minPrice, setMinPrice] = useState("");
  const [maxPrice, setMaxPrice] = useState("");
  const [minDuration, setMinDuration] = useState("");
  const [maxDuration, setMaxDuration] = useState("");
  const [availableDate, setAvailableDate] = useState("");
  const [collection, setCollection] = useState("");
  const [sort, setSort] = useState<SortValue>("popular");
  const [filtersOpen, setFiltersOpen] = useState(false);
  const appliedUrlFiltersRef = useRef(false);
  const resultsRef = useRef<HTMLDivElement>(null);
  const companiesRef = useRef<HTMLElement>(null);

  useEffect(() => {
    if (appliedUrlFiltersRef.current) return;

    const safeGet = (key: string) => {
      const v = searchParams?.get(key);
      return typeof v === "string" ? v.trim() : "";
    };

    const urlDestination = safeGet("destination") || safeGet("country");
    const urlCategory = safeGet("category");
    const urlMinPrice = safeGet("minPrice");
    const urlMaxPrice = safeGet("maxPrice");
    const urlMinDuration = safeGet("minDuration");
    const urlMaxDuration = safeGet("maxDuration");
    const urlCollection = safeGet("collection");

    appliedUrlFiltersRef.current = true;
    window.setTimeout(() => {
      if (urlDestination) setDestination(urlDestination);
      if (urlCategory) setCategory(urlCategory);
      if (urlMinPrice) setMinPrice(urlMinPrice);
      if (urlMaxPrice) setMaxPrice(urlMaxPrice);
      if (urlMinDuration) setMinDuration(urlMinDuration);
      if (urlMaxDuration) setMaxDuration(urlMaxDuration);
      if (urlCollection) setCollection(urlCollection);
    }, 0);
  }, [searchParams]);

  useEffect(() => {
    let cancelled = false;

    const loadMarketplace = async () => {
      setLoading(true);
      setPackagesError(false);
      setAgenciesError(false);

      const [packagesRes, agenciesRes, trendingRes, topRatedRes] = await Promise.allSettled([
        api.packages.getAll(0, 500),
        api.agencies.getAll(0, 300),
        api.recommendations.getTrending(24),
        api.recommendations.getTop_rated(24),
      ]);

      if (cancelled) return;

      if (packagesRes.status === "fulfilled") {
        setPackages(packagesRes.value);
      } else {
        setPackages([]);
        setPackagesError(true);
      }

      if (agenciesRes.status === "fulfilled") {
        setAgencies(agenciesRes.value);
      } else {
        setAgencies([]);
        setAgenciesError(true);
      }

      setTrendingIds(buildRankingMap(trendingRes.status === "fulfilled" ? trendingRes.value : []));
      setTopRatedIds(buildRankingMap(topRatedRes.status === "fulfilled" ? topRatedRes.value : []));
      setLoading(false);
    };

    void loadMarketplace();

    return () => {
      cancelled = true;
    };
  }, [reloadKey]);

  const retryLoad = () => setReloadKey((key) => key + 1);

  useEffect(() => {
    const token = getStoredToken();
    if (!token) return;

    const loadFavorites = async () => {
      try {
        const items = await api.favorites.list();
        setFavorites(new Set(items.map((item) => item.package_id)));
      } catch {
        setFavorites(new Set<number>());
      }
    };

    void loadFavorites();
  }, []);

  const activePackages = useMemo(
    () => packages.filter((pkg) => !pkg.status || pkg.status === "active"),
    [packages]
  );

  const rankingMaps = useMemo(
    () => ({ trendingRanks: trendingIds, topRatedRanks: topRatedIds }),
    [topRatedIds, trendingIds]
  );

  const agencyMap = useMemo(() => buildAgencyMap(agencies, activePackages), [activePackages, agencies]);

  const companies = useMemo(
    () => buildCompanySummaries(agencyMap, activePackages, rankingMaps, language),
    [activePackages, agencyMap, rankingMaps, language]
  );

  const categoryOptions = useMemo(
    () =>
      Array.from(new Set(activePackages.map((pkg) => (pkg.category || pkg.package_type || "").trim()).filter(Boolean))).sort(
        (a, b) => a.localeCompare(b)
      ),
    [activePackages]
  );

  const filteredPackages = useMemo(() => {
    const min = Number(minPrice);
    const max = Number(maxPrice);
    const minDays = Number(minDuration);
    const maxDays = Number(maxDuration);
    const visaFree = new Set(["Turkey", "Georgia", "Montenegro"]);

    const filtered = activePackages.filter((pkg) => {
      const packagePrice = getPackagePriceAmount(pkg);

      if (collection) {
        const c = collection.trim().toLowerCase();
        const cat = (pkg.category || pkg.package_type || "").trim().toLowerCase();
        if (c === "summer") {
          const summerOk =
            cat === "beach" || cat === "cruise" || cat === "city break" || ["Turkey", "Greece", "Spain", "Italy"].includes(pkg.country || "");
          if (!summerOk) return false;
        } else if (c === "budget") {
          if (packagePrice > 650) return false;
        } else if (c === "luxury") {
          if (!(cat === "luxury" || packagePrice >= 1700)) return false;
        } else if (c === "family") {
          if (cat !== "family") return false;
        } else if (c === "honeymoon") {
          if (cat !== "honeymoon") return false;
        } else if (c === "adventure") {
          if (!(cat === "adventure" || cat === "nature" || cat === "ski")) return false;
        } else if (c === "weekend") {
          if (!(pkg.duration_days <= 3 || cat === "city" || cat === "city break")) return false;
        } else if (c === "visa_free") {
          if (!visaFree.has(pkg.country || "")) return false;
        }
      }

      if (!matchesQuery(pkg, search, language)) return false;
      if (!matchesDestination(pkg, destination)) return false;
      if (company && String(pkg.agency_id) !== company) return false;
      if (category) {
        const currentCategory = (pkg.category || pkg.package_type || "").trim().toLowerCase();
        if (currentCategory !== category.toLowerCase()) return false;
      }
      if (minPrice && Number.isFinite(min) && packagePrice < min) return false;
      if (maxPrice && Number.isFinite(max) && packagePrice > max) return false;
      if (minDuration && Number.isFinite(minDays) && pkg.duration_days < minDays) return false;
      if (maxDuration && Number.isFinite(maxDays) && pkg.duration_days > maxDays) return false;
      if (availableDate && !matchesDateAvailability(pkg, availableDate)) return false;
      return true;
    });

    filtered.sort((a, b) => {
      if (sort === "alpha_asc") return a.title.localeCompare(b.title);
      if (sort === "alpha_desc") return b.title.localeCompare(a.title);
      if (sort === "price_asc") return getPackagePriceAmount(a) - getPackagePriceAmount(b);
      if (sort === "price_desc") return getPackagePriceAmount(b) - getPackagePriceAmount(a);
      if (sort === "rating") {
        return (
          (getPackageRating(b, rankingMaps.topRatedRanks) ?? 0) - (getPackageRating(a, rankingMaps.topRatedRanks) ?? 0) ||
          (getPackageReviewCount(b, rankingMaps) ?? 0) - (getPackageReviewCount(a, rankingMaps) ?? 0)
        );
      }
      if (sort === "newest") {
        const aStamp = new Date(a.created_at || a.updated_at || 0).getTime() || a.id;
        const bStamp = new Date(b.created_at || b.updated_at || 0).getTime() || b.id;
        return bStamp - aStamp;
      }
      return getPackagePopularityScore(b, rankingMaps) - getPackagePopularityScore(a, rankingMaps);
    });

    return filtered;
  }, [
    activePackages,
    availableDate,
    category,
    company,
    destination,
    getPackagePriceAmount,
    language,
    maxDuration,
    maxPrice,
    minDuration,
    minPrice,
    rankingMaps,
    search,
    sort,
  ]);

  // Restart the visible slice whenever a filter or the sort order changes.
  // State is adjusted during render (a supported React pattern) so the reset
  // lands in the same commit and never flashes the previous page size.
  const filterSignature = [
    search,
    destination,
    company,
    category,
    minPrice,
    maxPrice,
    minDuration,
    maxDuration,
    availableDate,
    collection,
    sort,
  ].join("\u0000");
  const [visibleCount, setVisibleCount] = useState(PACKAGE_PAGE_SIZE);
  const lastFilterSignatureRef = useRef(filterSignature);
  if (lastFilterSignatureRef.current !== filterSignature) {
    lastFilterSignatureRef.current = filterSignature;
    setVisibleCount(PACKAGE_PAGE_SIZE);
  }

  // Filtering/sorting run over the full ``filteredPackages`` dataset; only the
  // rendered slice is limited, so "Load more" never changes the results.
  const visiblePackages = useMemo(
    () => filteredPackages.slice(0, visibleCount),
    [filteredPackages, visibleCount]
  );
  const hasMorePackages = visiblePackages.length < filteredPackages.length;
  const loadMorePackages = () => setVisibleCount((count) => count + PACKAGE_PAGE_SIZE);

  const visibleCompanies = useMemo(
    () => buildCompanySummaries(agencyMap, filteredPackages, rankingMaps, language),
    [agencyMap, filteredPackages, rankingMaps, language]
  );

  const activeFilterCount = [
    search,
    destination,
    company,
    category,
    minPrice,
    maxPrice,
    minDuration,
    maxDuration,
    availableDate,
    collection,
  ].filter(Boolean).length;

  const resetFilters = () => {
    setSearch("");
    setDestination("");
    setCompany("");
    setCategory("");
    setMinPrice("");
    setMaxPrice("");
    setMinDuration("");
    setMaxDuration("");
    setAvailableDate("");
    setCollection("");
    setSort("popular");
  };

  const toggleFavorite = async (pkgId: number) => {
    const token = getStoredToken();

    if (!token) {
      try {
        const next = new Set(favorites);
        if (next.has(pkgId)) next.delete(pkgId);
        else next.add(pkgId);
        localStorage.setItem("favorites", JSON.stringify(Array.from(next)));
        setFavorites(next);
      } catch {
        return;
      }
      return;
    }

    const next = new Set(favorites);
    const hasFavorite = next.has(pkgId);

    try {
      if (hasFavorite) await api.favorites.remove(pkgId);
      else await api.favorites.add(pkgId);
      if (hasFavorite) next.delete(pkgId);
      else next.add(pkgId);
      setFavorites(next);
    } catch {
      return;
    }
  };

  const scrollToResults = () => resultsRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  const scrollToCompanies = () => companiesRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });

  return (
    <div className="min-h-screen bg-[#f7f8fc]">
      <section className="relative border-b border-slate-200/70 bg-[radial-gradient(circle_at_top,_rgba(2,42,107,0.12),_transparent_55%),linear-gradient(180deg,_#ffffff_0%,_#f7f8fc_100%)]">
        <div className="mx-auto max-w-7xl px-4 pb-12 pt-14 sm:px-6 lg:px-8 lg:pt-16">
          <div className="mx-auto max-w-3xl text-center">
            <span className="inline-flex items-center rounded-full bg-white px-4 py-2 text-xs font-black uppercase tracking-[0.24em] text-[#022A6B] shadow-sm shadow-slate-200">
              {t("marketplace_badge")}
            </span>
            <h1 className="mt-6 break-words text-4xl font-black tracking-[-0.04em] text-slate-950 sm:text-5xl">
              {t("marketplace_hero_title")}
            </h1>
            <p className="mx-auto mt-4 max-w-2xl text-base font-medium leading-7 text-slate-600 sm:text-lg">
              {t("marketplace_hero_subtitle")}
            </p>
            <div className="mt-5 flex flex-wrap items-center justify-center gap-3 text-sm font-bold text-slate-500">
              <Link href="/" className="transition hover:text-[#022A6B]">
                {t("common_home")}
              </Link>
              <span>/</span>
              <span className="text-slate-900">{t("nav_marketplace")}</span>
            </div>
          </div>

          <div className="mx-auto mt-9 max-w-5xl">
            <div className="rounded-[1.75rem] bg-white p-4 shadow-[0_28px_90px_-46px_rgba(15,23,42,0.45)] ring-1 ring-slate-200/70 sm:p-5">
              <div className="grid gap-3 md:grid-cols-2 lg:grid-cols-[1.4fr_1fr_1fr_auto]">
                <label className="block">
                  <span className={fieldLabelClass}>{t("search_destination")}</span>
                  <input
                    value={destination}
                    onChange={(e) => setDestination(e.target.value)}
                    placeholder={t("search_where")}
                    className={fieldClass}
                  />
                </label>
                <label className="block">
                  <span className={fieldLabelClass}>{t("marketplace_search_dates")}</span>
                  <input
                    value={availableDate}
                    onChange={(e) => setAvailableDate(e.target.value)}
                    type="date"
                    className={fieldClass}
                  />
                </label>
                <label className="block">
                  <span className={fieldLabelClass}>{t("search_budget")}</span>
                  <input
                    value={maxPrice}
                    onChange={(e) => setMaxPrice(e.target.value)}
                    inputMode="numeric"
                    placeholder={t("search_max_budget")}
                    className={fieldClass}
                  />
                </label>
                <div className="flex items-end md:col-span-2 lg:col-span-1">
                  <button
                    type="button"
                    onClick={scrollToResults}
                    className="inline-flex w-full items-center justify-center gap-2 rounded-2xl bg-[#022A6B] px-6 py-3 text-sm font-black text-white transition hover:bg-[#0B4BB8] lg:w-auto"
                  >
                    <svg className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth={2.5} viewBox="0 0 24 24" aria-hidden="true">
                      <path strokeLinecap="round" strokeLinejoin="round" d="M21 21l-4.35-4.35M17 10.5a6.5 6.5 0 11-13 0 6.5 6.5 0 0113 0z" />
                    </svg>
                    {t("search_button")}
                  </button>
                </div>
              </div>

              <div className="mt-4 flex flex-col gap-3 border-t border-slate-100 pt-4 sm:flex-row sm:items-center sm:justify-between">
                <button
                  type="button"
                  onClick={() => setFiltersOpen((prev) => !prev)}
                  aria-expanded={filtersOpen}
                  className="inline-flex items-center justify-center gap-2 rounded-2xl border border-slate-200 px-4 py-2.5 text-sm font-black text-slate-700 transition hover:border-slate-300 hover:bg-slate-50"
                >
                  <svg
                    className={`h-4 w-4 transition-transform ${filtersOpen ? "rotate-180" : ""}`}
                    fill="none"
                    stroke="currentColor"
                    strokeWidth={2.5}
                    viewBox="0 0 24 24"
                    aria-hidden="true"
                  >
                    <path strokeLinecap="round" strokeLinejoin="round" d="M19 9l-7 7-7-7" />
                  </svg>
                  {filtersOpen ? t("marketplace_less_filters") : t("marketplace_more_filters")}
                  {activeFilterCount > 0 ? (
                    <span className="rounded-full bg-[#022A6B] px-2 py-0.5 text-[11px] font-black text-white">{activeFilterCount}</span>
                  ) : null}
                </button>

                <div className="flex flex-wrap items-center gap-3 text-sm font-semibold text-slate-500">
                  <span className="rounded-full bg-[#022A6B]/6 px-4 py-2 font-black text-[#022A6B]">
                    {t("marketplace_stat_packages", { count: filteredPackages.length })}
                  </span>
                  <span className="rounded-full bg-[#FF6A1A]/8 px-4 py-2 font-black text-[#FF6A1A]">
                    {t("marketplace_stat_companies", { count: visibleCompanies.length })}
                  </span>
                  <button
                    type="button"
                    onClick={resetFilters}
                    className="rounded-2xl px-3 py-2 text-sm font-black text-slate-500 underline-offset-4 transition hover:text-[#022A6B] hover:underline"
                  >
                    {t("marketplace_reset_filters")}
                  </button>
                </div>
              </div>

              {filtersOpen ? (
                <div className="mt-4 grid gap-4 border-t border-slate-100 pt-5 md:grid-cols-2 lg:grid-cols-3">
                  <label className="block">
                    <span className={fieldLabelClass}>{t("marketplace_filter_package_name")}</span>
                    <input
                      value={search}
                      onChange={(e) => setSearch(e.target.value)}
                      placeholder={t("marketplace_filter_package_name_placeholder")}
                      className={fieldClass}
                    />
                  </label>
                  <label className="block">
                    <span className={fieldLabelClass}>{t("marketplace_filter_company")}</span>
                    <select value={company} onChange={(e) => setCompany(e.target.value)} className={fieldClass}>
                      <option value="">{t("marketplace_filter_company_all")}</option>
                      {companies.map((item) => (
                        <option key={item.agency.id} value={String(item.agency.id)}>
                          {getAgencyDisplayName(item.agency, language)}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="block">
                    <span className={fieldLabelClass}>{t("marketplace_filter_category")}</span>
                    <select value={category} onChange={(e) => setCategory(e.target.value)} className={fieldClass}>
                      <option value="">{t("marketplace_filter_category_all")}</option>
                      {categoryOptions.map((item) => (
                        <option key={item} value={item}>
                          {(() => {
                            const key = toCategoryKey(item);
                            const translated = t(key);
                            return translated === key ? item : translated;
                          })()}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="block">
                    <span className={fieldLabelClass}>{t("marketplace_filter_min_price")}</span>
                    <input
                      value={minPrice}
                      onChange={(e) => setMinPrice(e.target.value)}
                      inputMode="numeric"
                      placeholder="0"
                      className={fieldClass}
                    />
                  </label>
                  <label className="block">
                    <span className={fieldLabelClass}>{t("marketplace_filter_max_price")}</span>
                    <input
                      value={maxPrice}
                      onChange={(e) => setMaxPrice(e.target.value)}
                      inputMode="numeric"
                      placeholder="5000"
                      className={fieldClass}
                    />
                  </label>
                  <label className="block">
                    <span className={fieldLabelClass}>{t("marketplace_filter_min_duration")}</span>
                    <input
                      value={minDuration}
                      onChange={(e) => setMinDuration(e.target.value)}
                      inputMode="numeric"
                      placeholder="1"
                      className={fieldClass}
                    />
                  </label>
                  <label className="block">
                    <span className={fieldLabelClass}>{t("marketplace_filter_max_duration")}</span>
                    <input
                      value={maxDuration}
                      onChange={(e) => setMaxDuration(e.target.value)}
                      inputMode="numeric"
                      placeholder="14"
                      className={fieldClass}
                    />
                  </label>
                  <label className="block">
                    <span className={fieldLabelClass}>{t("marketplace_filter_sort")}</span>
                    <select value={sort} onChange={(e) => setSort(e.target.value as SortValue)} className={fieldClass}>
                      <option value="alpha_asc">{t("marketplace_sort_alpha_asc")}</option>
                      <option value="alpha_desc">{t("marketplace_sort_alpha_desc")}</option>
                      <option value="price_asc">{t("marketplace_sort_price_asc")}</option>
                      <option value="price_desc">{t("marketplace_sort_price_desc")}</option>
                      <option value="popular">{t("marketplace_sort_popular")}</option>
                      <option value="rating">{t("marketplace_sort_rating")}</option>
                      <option value="newest">{t("marketplace_sort_newest")}</option>
                    </select>
                  </label>
                </div>
              ) : null}
            </div>

            <div className="mt-4 flex justify-center">
              <button
                type="button"
                onClick={scrollToCompanies}
                className="inline-flex items-center gap-2 text-sm font-black text-[#022A6B] underline-offset-4 transition hover:underline"
              >
                {t("marketplace_view_all_companies")}
                <svg className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth={2.5} viewBox="0 0 24 24" aria-hidden="true">
                  <path strokeLinecap="round" strokeLinejoin="round" d="M17 8l4 4m0 0l-4 4m4-4H3" />
                </svg>
              </button>
            </div>
          </div>
        </div>
      </section>

      <div className="mx-auto max-w-7xl px-4 py-12 sm:px-6 lg:px-8 lg:py-16">
        <section ref={companiesRef} className="scroll-mt-24">
          <div className="mb-6 flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
            <div>
              <h2 className="text-3xl font-black tracking-[-0.04em] text-slate-950">{t("marketplace_section_companies")}</h2>
              <p className="mt-2 max-w-2xl text-sm font-medium leading-6 text-slate-500">
                {t("marketplace_companies_subtitle")}
              </p>
            </div>
          </div>

          {loading ? (
            <div className="rounded-[2rem] bg-white px-6 py-16 text-center font-bold text-slate-500 shadow-sm ring-1 ring-slate-200/70">
              {t("common_loading")}
            </div>
          ) : agenciesError ? (
            <div className="rounded-[2rem] bg-white px-6 py-16 text-center shadow-sm ring-1 ring-slate-200/70">
              <p className="text-lg font-black text-slate-900">{t("common_backend_offline")}</p>
              <button
                type="button"
                onClick={retryLoad}
                className="mt-5 inline-flex items-center justify-center rounded-2xl bg-[#022A6B] px-6 py-3 text-sm font-black text-white transition hover:bg-[#0B4BB8]"
              >
                {t("common_try_again")}
              </button>
            </div>
          ) : visibleCompanies.length === 0 ? (
            <div className="rounded-[2rem] bg-white px-6 py-16 text-center shadow-sm ring-1 ring-slate-200/70">
              <p className="text-lg font-black text-slate-900">{t("marketplace_empty_companies_title")}</p>
              <p className="mt-2 text-slate-500">{t("marketplace_empty_companies_subtitle")}</p>
            </div>
          ) : (
            <div className="-mx-4 flex snap-x gap-4 overflow-x-auto px-4 pb-2 sm:mx-0 sm:grid sm:grid-cols-2 sm:overflow-visible sm:px-0 lg:grid-cols-3 xl:grid-cols-4">
              {visibleCompanies.map((item) => (
                <Link
                  key={item.agency.id}
                  href={`/marketplace/company/${item.agency.id}`}
                  className="group flex w-[264px] shrink-0 snap-start flex-col overflow-hidden rounded-2xl bg-white shadow-[0_18px_50px_-34px_rgba(15,23,42,0.45)] ring-1 ring-slate-200/70 transition duration-300 hover:-translate-y-1 hover:shadow-[0_24px_60px_-30px_rgba(2,42,107,0.28)] sm:w-auto"
                >
                  <div className="relative h-24 overflow-hidden">
                    <Image
                      src={item.coverImage}
                      alt={getAgencyDisplayName(item.agency, language)}
                      fill
                      sizes="(max-width: 640px) 264px, (max-width: 1280px) 50vw, 25vw"
                      className="object-cover transition duration-700 group-hover:scale-105"
                    />
                    <div className="absolute inset-0 bg-gradient-to-t from-slate-950/45 to-transparent" />
                    <span
                      className={`absolute right-3 top-3 inline-flex items-center rounded-full px-2.5 py-1 text-[11px] font-black backdrop-blur ${
                        item.verified ? "bg-emerald-50/95 text-emerald-700" : "bg-white/90 text-slate-600"
                      }`}
                    >
                      {item.verified ? t("marketplace_company_badge_verified") : t("marketplace_company_badge_growing")}
                    </span>
                  </div>

                  <div className="flex flex-1 flex-col p-4">
                    <div className="flex items-center gap-3">
                      <div className="relative flex h-11 w-11 shrink-0 items-center justify-center overflow-hidden rounded-xl bg-gradient-to-br from-[#022A6B] to-[#0B4BB8] text-sm font-black text-white">
                        {item.logoUrl ? (
                          <Image
                            src={item.logoUrl}
                            alt={`${getAgencyDisplayName(item.agency, language)} logo`}
                            fill
                            sizes="44px"
                            className="object-cover"
                          />
                        ) : (
                          getAgencyInitials(item.agency.name)
                        )}
                      </div>
                      <div className="min-w-0 flex-1">
                        <h3 className="truncate text-base font-black tracking-[-0.02em] text-slate-950 transition group-hover:text-[#022A6B]">
                          {getAgencyDisplayName(item.agency, language)}
                        </h3>
                        <p className="mt-0.5 flex items-center gap-1.5 text-xs font-bold text-slate-500">
                          {item.rating !== null ? (
                            <>
                              <span className="text-amber-500">★</span>
                              <span className="text-slate-900">{item.rating}</span>
                              <span className="text-slate-300">·</span>
                              <span className="truncate">{t("details_reviews", { count: item.reviewCount ?? 0 })}</span>
                            </>
                          ) : (
                            <span className="truncate">{t("reviews_none_title")}</span>
                          )}
                        </p>
                      </div>
                    </div>

                    <p className="mt-3 line-clamp-2 text-sm leading-6 text-slate-500">
                      {getAgencyDisplayDescription(item.agency, language)}
                    </p>

                    <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3">
                      <span className="text-xs font-bold uppercase tracking-[0.16em] text-slate-400">
                        {item.packageCount} {t("marketplace_company_label_packages")}
                      </span>
                      <span className="inline-flex items-center gap-1 text-xs font-black text-[#022A6B] transition group-hover:gap-2">
                        {t("marketplace_view_packages")}
                        <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" strokeWidth={2.5} viewBox="0 0 24 24" aria-hidden="true">
                          <path strokeLinecap="round" strokeLinejoin="round" d="M17 8l4 4m0 0l-4 4m4-4H3" />
                        </svg>
                      </span>
                    </div>
                  </div>
                </Link>
              ))}
            </div>
          )}
        </section>

        <div ref={resultsRef} className="mt-14 scroll-mt-24">
          <section>
            <div className="mb-6 flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
              <div>
                <h2 className="text-3xl font-black tracking-[-0.04em] text-slate-950">{t("marketplace_section_packages")}</h2>
                <p className="mt-2 max-w-2xl text-sm font-medium leading-6 text-slate-500">
                  {t("marketplace_packages_subtitle")}
                </p>
              </div>
            </div>

            {loading ? (
              <div className="rounded-[2rem] bg-white px-6 py-16 text-center font-bold text-slate-500 shadow-sm ring-1 ring-slate-200/70">
                {t("common_loading")}
              </div>
            ) : packagesError ? (
              <div className="rounded-[2rem] bg-white px-6 py-16 text-center shadow-sm ring-1 ring-slate-200/70">
                <p className="text-lg font-black text-slate-900">{t("common_backend_offline")}</p>
                <button
                  type="button"
                  onClick={retryLoad}
                  className="mt-5 inline-flex items-center justify-center rounded-2xl bg-[#022A6B] px-6 py-3 text-sm font-black text-white transition hover:bg-[#0B4BB8]"
                >
                  {t("common_try_again")}
                </button>
              </div>
            ) : filteredPackages.length === 0 ? (
              <div className="rounded-[2rem] bg-white px-6 py-16 text-center shadow-sm ring-1 ring-slate-200/70">
                <p className="text-lg font-black text-slate-900">{t("marketplace_empty_packages_title")}</p>
                <p className="mt-2 text-slate-500">{t("marketplace_empty_packages_subtitle")}</p>
              </div>
            ) : (
              <>
              <div className="grid gap-6 md:grid-cols-2 xl:grid-cols-3">
                {visiblePackages.map((pkg) => {
                  const companyInfo = agencyMap.get(pkg.agency_id);
                  const rating = getPackageRating(pkg, rankingMaps.topRatedRanks);
                  const reviewCount = getPackageReviewCount(pkg, rankingMaps);
                  const isFavorite = favorites.has(pkg.id);
                  const discountPercent = getDiscountPercent(pkg);
                  const originalPrice = getDiscountedPackagePrice(pkg);
                  const includedServices = getPackageIncludedServices(pkg).slice(0, 3);
                  const dateLabels = getPackageAvailableDateRanges(pkg).slice(0, 2);
                  const companyLogo = getAgencyLogoUrl(companyInfo);

                  return (
                    <article
                      key={pkg.id}
                      className="group flex flex-col overflow-hidden rounded-[1.6rem] bg-white shadow-[0_24px_80px_-44px_rgba(15,23,42,0.52)] ring-1 ring-slate-200/70 transition duration-300 hover:-translate-y-1.5 hover:shadow-[0_30px_80px_-38px_rgba(2,42,107,0.30)]"
                    >
                      <div className="relative aspect-[4/3] overflow-hidden">
                        <Image
                          src={getPackagePrimaryImage(pkg)}
                          alt={getPackageDisplayTitle(pkg, language)}
                          fill
                          sizes="(max-width: 768px) 100vw, (max-width: 1280px) 50vw, 33vw"
                          className="object-cover transition duration-700 group-hover:scale-105"
                        />
                        <div className="absolute inset-x-0 top-0 flex items-start justify-between p-4">
                          <span className="rounded-full bg-white/92 px-3 py-1.5 text-xs font-black uppercase tracking-[0.18em] text-[#022A6B] backdrop-blur">
                            {getPackageDisplayCountry(pkg, language) || getPackageDisplayDestination(pkg, language)}
                          </span>
                          <button
                            type="button"
                            onClick={() => void toggleFavorite(pkg.id)}
                            className={`inline-flex h-11 w-11 items-center justify-center rounded-full backdrop-blur transition ${
                              isFavorite
                                ? "bg-white text-rose-500 shadow-lg shadow-rose-100"
                                : "bg-white/92 text-slate-700 shadow-lg shadow-slate-200/70 hover:text-rose-500"
                            }`}
                            aria-label={isFavorite ? t("results_fav_remove") : t("results_fav_add")}
                          >
                            <svg className="h-5 w-5" fill="currentColor" viewBox="0 0 24 24" aria-hidden="true">
                              <path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5A4.5 4.5 0 0 1 6.5 4c1.74 0 3.41.81 4.5 2.09A6 6 0 0 1 15.5 4 4.5 4.5 0 0 1 20 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35Z" />
                            </svg>
                          </button>
                        </div>
                        <div className="absolute bottom-4 left-4 flex flex-wrap items-center gap-2">
                          <span className="rounded-full bg-slate-950/78 px-3 py-1.5 text-xs font-black uppercase tracking-[0.18em] text-white backdrop-blur">
                            {t("details_duration", { days: pkg.duration_days })}
                          </span>
                          {discountPercent ? (
                            <span className="rounded-full bg-[#FF6A1A] px-3 py-1.5 text-xs font-black uppercase tracking-[0.18em] text-white">
                              {t("marketplace_discount_badge", { percent: discountPercent })}
                            </span>
                          ) : null}
                        </div>
                      </div>

                      <div className="flex flex-1 flex-col gap-4 p-5">
                        <div className="flex items-start justify-between gap-4">
                          <div className="min-w-0 flex-1">
                            <h3 className="line-clamp-2 min-h-[3.5rem] text-xl font-black leading-snug tracking-[-0.03em] text-slate-950">
                              {getPackageDisplayTitle(pkg, language)}
                            </h3>
                            <p className="mt-1 line-clamp-1 text-sm font-semibold text-slate-500">
                              {getPackageDisplayDestination(pkg, language)}
                              {getPackageDisplayCountry(pkg, language) ? `, ${getPackageDisplayCountry(pkg, language)}` : ""}
                            </p>
                          </div>
                          <div className="shrink-0 text-right">
                            <p className="text-xs font-black uppercase tracking-[0.18em] text-slate-400">{t("marketplace_label_from")}</p>
                            <p className="mt-1 text-xl font-black text-[#022A6B]">{formatPackageMoney(pkg)}</p>
                            {originalPrice && originalPrice > pkg.price ? (
                              <p className="mt-1 text-xs font-bold text-slate-400 line-through">{formatCurrency(originalPrice, "AZN")}</p>
                            ) : null}
                          </div>
                        </div>

                        <div className="flex items-center gap-2 text-sm font-semibold text-slate-500">
                          {rating !== null ? (
                            <>
                              <span className="font-black text-amber-500">★</span>
                              <span className="font-black text-slate-900">{rating}</span>
                              <span>{t("details_reviews", { count: reviewCount ?? 0 })}</span>
                            </>
                          ) : (
                            <span>{t("reviews_none_title")}</span>
                          )}
                        </div>

                        <p className="line-clamp-2 min-h-12 text-sm leading-6 text-slate-600">
                          {getPackageDisplayDescription(pkg, language)}
                        </p>

                        <div className="flex flex-wrap gap-2">
                          {includedServices.map((service) => (
                            <span key={service} className="rounded-full bg-slate-100 px-3 py-1.5 text-xs font-bold text-slate-600">
                              {service}
                            </span>
                          ))}
                        </div>

                        {dateLabels.length > 0 ? (
                          <div className="rounded-2xl bg-[#022A6B]/[0.03] px-4 py-3">
                            <p className="text-xs font-black uppercase tracking-[0.18em] text-slate-400">{t("marketplace_label_available_dates")}</p>
                            <div className="mt-2 flex flex-wrap gap-2">
                              {dateLabels.map((range) => (
                                <span key={range.label} className="rounded-full bg-white px-3 py-1.5 text-xs font-bold text-[#022A6B] ring-1 ring-slate-200">
                                  {range.label}
                                </span>
                              ))}
                            </div>
                          </div>
                        ) : null}

                        <Link
                          href={`/marketplace/company/${pkg.agency_id}`}
                          className="flex items-center gap-3 rounded-2xl bg-slate-50 px-4 py-3 transition hover:bg-slate-100"
                        >
                          <div className="relative flex h-10 w-10 shrink-0 items-center justify-center overflow-hidden rounded-xl bg-gradient-to-br from-[#022A6B] to-[#0B4BB8] text-xs font-black text-white">
                            {companyLogo ? (
                              <Image
                                src={companyLogo}
                                alt={`${companyInfo ? getAgencyDisplayName(companyInfo, language) : pkg.agency?.name || "Company"} logo`}
                                fill
                                sizes="40px"
                                className="object-cover"
                              />
                            ) : (
                              getAgencyInitials(companyInfo?.name || pkg.agency?.name || "TP")
                            )}
                          </div>
                          <div className="min-w-0">
                            <p className="text-xs font-black uppercase tracking-[0.18em] text-slate-400">{t("marketplace_label_company")}</p>
                            <p className="mt-0.5 truncate font-black text-slate-900">
                              {companyInfo ? getAgencyDisplayName(companyInfo, language) : pkg.agency?.name || t("booking_partner")}
                            </p>
                          </div>
                        </Link>

                        <div className="mt-auto grid gap-3 pt-2 sm:grid-cols-2">
                          <Link
                            href={`/details/${pkg.id}`}
                            className="inline-flex w-full items-center justify-center rounded-2xl border border-slate-200 px-5 py-3 text-sm font-black text-slate-700 transition hover:border-slate-300 hover:bg-slate-50"
                          >
                            {t("marketplace_view_details")}
                          </Link>
                          <Link
                            href={`/details/${pkg.id}`}
                            className="inline-flex w-full items-center justify-center rounded-2xl bg-[#022A6B] px-5 py-3 text-sm font-black text-white transition hover:bg-[#0B4BB8]"
                          >
                            {t("booking_book_now")}
                          </Link>
                        </div>
                      </div>
                    </article>
                  );
                })}
              </div>

              <div className="mt-10 flex flex-col items-center gap-4">
                <p className="text-sm font-black text-slate-500">
                  {t("marketplace_showing_count", {
                    visible: visiblePackages.length,
                    total: filteredPackages.length,
                  })}
                </p>
                {hasMorePackages ? (
                  <button
                    type="button"
                    onClick={loadMorePackages}
                    className="inline-flex items-center gap-2 rounded-2xl bg-[#022A6B] px-8 py-3 text-sm font-black text-white transition hover:bg-[#0B4BB8]"
                  >
                    {t("common_load_more")}
                    <svg className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth={2.5} viewBox="0 0 24 24" aria-hidden="true">
                      <path strokeLinecap="round" strokeLinejoin="round" d="M19 9l-7 7-7-7" />
                    </svg>
                  </button>
                ) : null}
              </div>
              </>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
