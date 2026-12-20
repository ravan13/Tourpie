"use client";

import Image from "next/image";
import Link from "next/link";
import { api, getStoredToken, Package } from "@/lib/api";
import FiltersSidebar from "@/components/FiltersSidebar";
import { useLanguage } from "@/context/LanguageContext";
import { useMemo, useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";

type SortKey = "recommended" | "price_asc" | "price_desc" | "top_rated";

function parseNumber(value: string | null) {
  if (!value) return undefined;
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 ? n : undefined;
}

type SamplePackage = {
  id: number;
  title: string;
  destination: string;
  country: string;
  duration_days: number;
  duration_nights: number;
  price: number;
  base_currency: "USD";
  description: string;
  image_url: string;
};

const SAMPLE_PACKAGES: SamplePackage[] = [
  {
    id: -1,
    title: "Bali Island Escape",
    destination: "Bali",
    country: "Indonesia",
    duration_days: 5,
    duration_nights: 4,
    price: 899,
    base_currency: "USD",
    description: "Beachfront resorts, emerald rice terraces and ancient temples on the Island of the Gods.",
    image_url: "https://images.unsplash.com/photo-1537996194471-e657df975ab4?q=80&w=1200&auto=format&fit=crop",
  },
  {
    id: -2,
    title: "Dubai City Lights",
    destination: "Dubai",
    country: "UAE",
    duration_days: 4,
    duration_nights: 3,
    price: 749,
    base_currency: "USD",
    description: "Skyline views, desert safaris and world-class shopping in the heart of the Emirates.",
    image_url: "https://images.unsplash.com/photo-1512453979798-5ea266f8880c?q=80&w=1200&auto=format&fit=crop",
  },
  {
    id: -3,
    title: "Istanbul Two Continents",
    destination: "Istanbul",
    country: "Türkiye",
    duration_days: 5,
    duration_nights: 4,
    price: 699,
    base_currency: "USD",
    description: "Bazaars, the Bosphorus and centuries of history where Europe meets Asia.",
    image_url: "https://images.unsplash.com/photo-1524231757912-21f4fe3a7200?q=80&w=1200&auto=format&fit=crop",
  },
  {
    id: -4,
    title: "Paris Romantic Getaway",
    destination: "Paris",
    country: "France",
    duration_days: 5,
    duration_nights: 4,
    price: 1190,
    base_currency: "USD",
    description: "The Eiffel Tower, riverside cafés and world-famous art in the City of Light.",
    image_url: "https://images.unsplash.com/photo-1502602898657-3e91760cbb34?q=80&w=1200&auto=format&fit=crop",
  },
  {
    id: -5,
    title: "Tbilisi & Caucasus",
    destination: "Tbilisi",
    country: "Georgia",
    duration_days: 4,
    duration_nights: 3,
    price: 549,
    base_currency: "USD",
    description: "Winding old-town lanes, warm hospitality and mountain views in Georgia's capital.",
    image_url: "https://images.unsplash.com/photo-1565008576549-57569a49371d?q=80&w=1200&auto=format&fit=crop",
  },
  {
    id: -6,
    title: "Maldives Overwater Retreat",
    destination: "Malé",
    country: "Maldives",
    duration_days: 6,
    duration_nights: 5,
    price: 2190,
    base_currency: "USD",
    description: "Private overwater villas, crystal-clear lagoons and unforgettable sunsets.",
    image_url: "https://images.unsplash.com/photo-1514282401047-d79a71a590e8?q=80&w=1200&auto=format&fit=crop",
  },
];

export default function ResultsPage() {
  const { t, currency, getPackagePriceAmount, formatPackageMoney } = useLanguage();
  const searchParams = useSearchParams();
  const spKey = searchParams.toString();

  const min_budget = parseNumber(searchParams.get("min_budget"));
  const max_budget = parseNumber(searchParams.get("max_budget"));
  const country = (searchParams.get("country") || "").trim() || undefined;
  const city = (searchParams.get("city") || "").trim() || undefined;
  const region = (searchParams.get("region") || "").trim() || undefined;
  const destination = (searchParams.get("destination") || "").trim() || undefined;
  const category = (searchParams.get("category") || "").trim() || undefined;
  const currencyParam = (searchParams.get("currency") || "").trim().toUpperCase() || undefined;
  const depart_date = (searchParams.get("depart_date") || "").trim() || undefined;
  const return_date = (searchParams.get("return_date") || "").trim() || undefined;
  const flexible_days = parseNumber(searchParams.get("flexible_days"));
  const adults = parseNumber(searchParams.get("adults")) ?? 2;
  const children = parseNumber(searchParams.get("children")) ?? 0;
  const teenagers = parseNumber(searchParams.get("teenagers")) ?? 0;
  const infants = parseNumber(searchParams.get("infants")) ?? 0;
  const people = Math.max(1, adults + children + teenagers + infants);
  const duration_min = parseNumber(searchParams.get("duration_min"));
  const duration_max = parseNumber(searchParams.get("duration_max"));
  const package_type = (searchParams.get("package_type") || "").trim() || undefined;
  const hotel_rating_min = parseNumber(searchParams.get("hotel_rating_min"));
  const transportation_type = (searchParams.get("transportation_type") || "").trim() || undefined;

  const [sort, setSort] = useState<SortKey>("recommended");
  const [loading, setLoading] = useState(true);
  const [packages, setPackages] = useState<Package[]>([]);
  const [favorites, setFavorites] = useState<Set<number>>(() => {
    if (typeof window === "undefined") return new Set<number>();
    try {
      const raw = localStorage.getItem("favorites");
      const ids = raw ? (JSON.parse(raw) as number[]) : [];
      return new Set(ids.filter((x) => typeof x === "number"));
    } catch {
      return new Set<number>();
    }
  });

  useEffect(() => {
    const token = getStoredToken();
    if (!token) return;
    const loadFavorites = async () => {
      try {
        const favs = await api.favorites.list();
        setFavorites(new Set(favs.map((f) => f.package_id)));
      } catch {
        return;
      }
    };
    void loadFavorites();
  }, []);

  useEffect(() => {
    const fetchResults = async () => {
      try {
        setLoading(true);
        const sort_by: "cheapest" | "best_value" | "popular" =
          sort === "top_rated" ? "popular" : sort === "recommended" ? "best_value" : "cheapest";
        const data = await api.packages.searchAdvanced({
          min_budget,
          max_budget,
          people,
          adults,
          children,
          teenagers,
          infants,
          destination,
          country,
          city,
          region,
          category,
          package_type,
          hotel_rating_min,
          transportation_type,
          currency: (currencyParam as import("@/context/LanguageContext").Currency) || currency,
          depart_date,
          return_date,
          flexible_days,
          duration_min,
          duration_max,
          sort_by,
        });
        setPackages(data);
      } catch {
        setPackages([]);
      } finally {
        setLoading(false);
      }
    };
    void fetchResults();
  }, [
    adults,
    children,
    city,
    country,
    currency,
    currencyParam,
    depart_date,
    destination,
    duration_max,
    duration_min,
    flexible_days,
    hotel_rating_min,
    infants,
    max_budget,
    min_budget,
    package_type,
    people,
    region,
    return_date,
    sort,
    teenagers,
    transportation_type,
    category,
  ]);

  useEffect(() => {
    try {
      if (typeof window === "undefined") return;
      sessionStorage.setItem("tourpie:last_results_query", window.location.search || "");
    } catch {
      return;
    }
  }, [spKey]);

  const filtered = useMemo(() => {
    const sorted = [...packages];
    if (sort === "price_asc") sorted.sort((a, b) => getPackagePriceAmount(a) - getPackagePriceAmount(b));
    if (sort === "price_desc") sorted.sort((a, b) => getPackagePriceAmount(b) - getPackagePriceAmount(a));
    if (sort === "top_rated") sorted.sort((a, b) => a.id - b.id);
    return sorted;
  }, [packages, sort, getPackagePriceAmount]);

  const title = destination
    ? t("results_title_destination", { destination })
    : category
      ? t("results_title_category", { category })
      : t("results_title_all");

  return (
    <div className="min-h-screen bg-gray-50">
      <div className="bg-blue-600 pt-32 pb-20 px-4">
        <div className="max-w-7xl mx-auto">
          <h1 className="text-4xl md:text-5xl font-black text-white mb-4">{title}</h1>
          <div className="flex items-center gap-3 text-blue-100 font-medium">
            <Link href="/" className="hover:text-white transition-colors">
              {t("common_home")}
            </Link>
            <span>/</span>
            <span className="text-white">{t("results_breadcrumb")}</span>
          </div>
        </div>
      </div>

      <div className="max-w-7xl mx-auto px-4 py-16">
        <div className="flex flex-col lg:flex-row gap-10">
          <div className="lg:w-80">
            <FiltersSidebar />
          </div>

          <div className="flex-1">
            <div className="flex flex-col md:flex-row justify-between items-start md:items-center mb-10 gap-4">
              <div className="text-gray-900">
                {!loading && filtered.length === 0 ? (
                  <span className="text-2xl font-black uppercase tracking-widest">
                    {t("results_sample_heading")}
                  </span>
                ) : (
                  <>
                    <span className="text-3xl font-black">{filtered.length}</span>
                    <span className="text-gray-500 font-bold ml-2 uppercase tracking-widest text-sm">
                      {t("results_packages_found")}
                    </span>
                  </>
                )}
              </div>
              <select
                value={sort}
                onChange={(e) => setSort(e.target.value as SortKey)}
                className="bg-white border border-gray-200 rounded-2xl px-6 py-3 text-sm font-bold text-gray-700 focus:outline-none focus:ring-2 focus:ring-blue-500 shadow-sm"
              >
                <option value="recommended">{t("results_sort_recommended")}</option>
                <option value="price_asc">{t("results_sort_price_low")}</option>
                <option value="price_desc">{t("results_sort_price_high")}</option>
                <option value="top_rated">{t("results_sort_top_rated")}</option>
              </select>
            </div>

            <div className="grid grid-cols-1 gap-8">
              {loading ? (
                <div className="bg-white rounded-[3rem] border border-gray-100 py-24 text-center">
                  <div className="text-gray-500 font-bold">{t("common_loading")}</div>
                </div>
              ) : filtered.length > 0 ? (
                filtered.map((pkg) => {
                  const isFavorite = favorites.has(pkg.id);
                  return (
                    <div
                      key={pkg.id}
                      className="bg-white rounded-[2.5rem] border border-gray-100 overflow-hidden flex flex-col md:flex-row hover:shadow-[0_32px_64px_-12px_rgba(0,0,0,0.1)] transition-all duration-500 group"
                    >
                      <div className="relative w-full md:w-80 h-64 md:h-auto overflow-hidden">
                        <Image
                          src={
                            pkg.image_url ||
                            "https://images.unsplash.com/photo-1502791451862-7bd8c1df43a7?q=80&w=2000&auto=format&fit=crop"
                          }
                          alt={pkg.title}
                          fill
                          className="object-cover group-hover:scale-110 transition-transform duration-700"
                          sizes="(max-width: 768px) 100vw, 400px"
                        />
                        <div className="absolute top-6 left-6 bg-white/90 backdrop-blur px-4 py-1.5 rounded-xl text-xs font-black text-blue-600 uppercase tracking-widest">
                          {t("results_days", { days: pkg.duration_days })}
                        </div>
                      </div>
                      <div className="p-8 flex-1 flex flex-col justify-between">
                        <div>
                          <div className="flex justify-between items-start mb-4">
                            <h3 className="text-2xl font-black text-gray-900 group-hover:text-blue-600 transition-colors">
                              {pkg.title}
                            </h3>
                            <div className="text-3xl font-black text-blue-600">{formatPackageMoney(pkg)}</div>
                          </div>
                          <div className="flex items-center gap-2 text-gray-500 font-bold text-sm mb-6">
                            <span>
                              📍 {pkg.destination}
                            </span>
                            {pkg.category && (
                              <>
                                <span className="text-gray-300">•</span>
                                <span className="text-blue-500 uppercase tracking-tighter">#{pkg.category}</span>
                              </>
                            )}
                          </div>
                          <div className="flex items-center gap-3 mb-8">
                            <div className="flex text-yellow-400 text-lg">{"★".repeat(5)}</div>
                            <span className="text-sm font-black text-gray-900">4.8</span>
                            <span className="text-sm text-gray-400 font-medium">{t("results_reviews")}</span>
                          </div>
                        </div>
                        <div className="flex gap-4">
                          <Link
                            href={`/details/${pkg.id}`}
                            className="flex-1 text-center bg-gray-900 hover:bg-blue-600 text-white font-black py-4 rounded-2xl transition-all duration-300 shadow-lg hover:shadow-blue-200"
                          >
                            {t("results_view_details")}
                          </Link>
                          <button
                            type="button"
                            onClick={() => {
                              const token = getStoredToken();
                              if (!token) {
                                setFavorites((prev) => {
                                  const next = new Set(prev);
                                  if (next.has(pkg.id)) next.delete(pkg.id);
                                  else next.add(pkg.id);
                                  localStorage.setItem("favorites", JSON.stringify(Array.from(next)));
                                  return next;
                                });
                                return;
                              }
                              void (async () => {
                                try {
                                  if (isFavorite) await api.favorites.remove(pkg.id);
                                  else await api.favorites.add(pkg.id);
                                  setFavorites((prev) => {
                                    const next = new Set(prev);
                                    if (next.has(pkg.id)) next.delete(pkg.id);
                                    else next.add(pkg.id);
                                    return next;
                                  });
                                } catch {
                                  return;
                                }
                              })();
                            }}
                            className={`px-5 py-4 rounded-2xl transition-all duration-300 border ${
                              isFavorite
                                ? "bg-red-50 text-red-600 border-red-100"
                                : "bg-gray-50 hover:bg-red-50 text-gray-400 hover:text-red-500 border-gray-100"
                            }`}
                            aria-label={isFavorite ? t("results_fav_remove") : t("results_fav_add")}
                          >
                            <svg className="w-6 h-6" fill="currentColor" viewBox="0 0 24 24">
                              <path d="M4.318 6.318a4.5 4.5 0 000 6.364L12 20.364l7.682-7.682a4.5 4.5 0 00-6.364-6.364L12 7.636l-1.318-1.318a4.5 4.5 0 00-6.364 0z" />
                            </svg>
                          </button>
                        </div>
                      </div>
                    </div>
                  );
                })
              ) : (
                <div className="space-y-8">
                  <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 bg-blue-50 border border-blue-100 rounded-[2rem] px-6 py-5">
                    <p className="text-blue-900/90 font-semibold flex items-center gap-3">
                      <span className="text-2xl">✨</span>
                      {t("results_sample_notice")}
                    </p>
                    <Link
                      href="/"
                      className="shrink-0 text-sm font-black text-blue-600 hover:text-blue-700 uppercase tracking-widest"
                    >
                      {t("results_reset")}
                    </Link>
                  </div>

                  <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-8">
                    {SAMPLE_PACKAGES.map((pkg) => (
                      <div
                        key={pkg.id}
                        className="bg-white rounded-[2rem] border border-gray-100 overflow-hidden flex flex-col hover:shadow-[0_32px_64px_-12px_rgba(0,0,0,0.1)] transition-all duration-500"
                      >
                        <div className="relative w-full h-52 overflow-hidden">
                          <Image
                            src={pkg.image_url}
                            alt={`${pkg.destination}, ${pkg.country}`}
                            fill
                            className="object-cover"
                            sizes="(max-width: 768px) 100vw, (max-width: 1024px) 50vw, 360px"
                          />
                          <div className="absolute top-4 left-4 bg-amber-400 text-amber-950 px-3 py-1 rounded-full text-[11px] font-black uppercase tracking-widest shadow">
                            {t("results_sample_badge")}
                          </div>
                          <div className="absolute bottom-4 left-4 bg-white/90 backdrop-blur px-3 py-1.5 rounded-xl text-xs font-black text-blue-600 uppercase tracking-widest">
                            {t("results_sample_duration", { days: pkg.duration_days, nights: pkg.duration_nights })}
                          </div>
                        </div>
                        <div className="p-6 flex-1 flex flex-col">
                          <div className="text-xs font-black text-blue-600 uppercase tracking-widest mb-2">
                            📍 {pkg.destination}, {pkg.country}
                          </div>
                          <h3 className="text-xl font-black text-gray-900 mb-2">{pkg.title}</h3>
                          <p className="text-sm text-gray-500 font-medium mb-5 flex-1">{pkg.description}</p>
                          <div className="text-[11px] font-bold text-gray-400 uppercase tracking-widest">
                            {t("results_sample_from")}
                          </div>
                          <div className="text-2xl font-black text-blue-600">{formatPackageMoney(pkg)}</div>
                          <button
                            type="button"
                            disabled
                            title={t("results_sample_badge")}
                            className="mt-5 w-full bg-gray-100 text-gray-400 font-black py-3.5 rounded-2xl cursor-not-allowed"
                          >
                            {t("results_sample_cta")}
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

