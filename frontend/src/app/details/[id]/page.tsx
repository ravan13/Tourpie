"use client";

import Image from "next/image";
import Link from "next/link";
import { api, getStoredToken, Review } from "@/lib/api";
import BookingForm from "@/components/BookingForm";
import { useParams } from "next/navigation";
import { useEffect, useMemo, useState } from "react";
import { useLanguage } from "@/context/LanguageContext";
import { useRouter } from "next/navigation";
import type { MarketplacePackage } from "@/lib/marketplace";
import { getPackageDisplayDescription, getPackageDisplayDestination, getPackageDisplayTitle } from "@/lib/marketplace";
import { useCurrentUser } from "@/hooks/useCurrentUser";

function sanitizeImageSrc(value: unknown) {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

const REVIEW_MAX_LENGTH = 1000;
const REVIEWABLE_BOOKING_STATUSES = ["completed", "confirmed", "in_progress"];
const DATE_LOCALES: Record<string, string> = {
  en: "en-US",
  ru: "ru-RU",
  az: "az-AZ",
  tr: "tr-TR",
};

function formatReviewDate(value: string | null | undefined, language: string) {
  if (!value) return "";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "";
  try {
    return parsed.toLocaleDateString(DATE_LOCALES[language] || "en-US", {
      year: "numeric",
      month: "short",
      day: "numeric",
    });
  } catch {
    return parsed.toLocaleDateString("en-US", { year: "numeric", month: "short", day: "numeric" });
  }
}

export default function PackageDetailsPage() {
  const { t, language } = useLanguage();
  const { user: me } = useCurrentUser();
  const params = useParams<{ id: string }>();
  const id = params?.id;
  const router = useRouter();
  const resultsHref = useMemo(() => {
    try {
      const raw = sessionStorage.getItem("tourpie:last_results_query") || "";
      const q = raw && raw.startsWith("?") ? raw : raw ? `?${raw}` : "";
      return `/results${q}`;
    } catch {
      return "/results";
    }
  }, []);

  const [pkg, setPkg] = useState<MarketplacePackage | null>(null);
  const [reviews, setReviews] = useState<Review[]>([]);
  const [status, setStatus] = useState<"loading" | "ready" | "not_found" | "error">("loading");
  const [reloadKey, setReloadKey] = useState(0);
  const [favorite, setFavorite] = useState(false);
  const [savingFavorite, setSavingFavorite] = useState(false);
  const [startingChat, setStartingChat] = useState(false);

  const [reviewRating, setReviewRating] = useState(0);
  const [reviewComment, setReviewComment] = useState("");
  const [reviewSubmitting, setReviewSubmitting] = useState(false);
  const [reviewEligible, setReviewEligible] = useState(false);
  const [reviewFeedback, setReviewFeedback] = useState<{ type: "success" | "error"; message: string } | null>(null);

  useEffect(() => {
    let cancelled = false;

    const fetchDetails = async () => {
      if (!id || !/^\d+$/.test(String(id))) {
        setStatus("not_found");
        setPkg(null);
        setReviews([]);
        return;
      }

      setStatus("loading");
      try {
        const [data, pkgReviews] = await Promise.all([
          api.packages.getOne(id),
          api.packages.getReviews(id),
        ]);
        if (cancelled) return;
        setPkg(data);
        setReviews(pkgReviews);
        setStatus("ready");
        const token = getStoredToken();
        if (token) {
          try {
            const favs = await api.favorites.list();
            if (!cancelled) setFavorite(favs.some((f) => f.package_id === Number(id)));
          } catch {
            if (!cancelled) setFavorite(false);
          }
        } else {
          try {
            const raw = localStorage.getItem("favorites");
            const ids = raw ? (JSON.parse(raw) as number[]) : [];
            if (!cancelled) setFavorite(ids.includes(Number(id)));
          } catch {
            if (!cancelled) setFavorite(false);
          }
        }
      } catch (error) {
        if (cancelled) return;
        const message = error instanceof Error ? error.message : "";
        setPkg(null);
        setReviews([]);
        setStatus(/not found/i.test(message) ? "not_found" : "error");
      }
    };
    void fetchDetails();

    return () => {
      cancelled = true;
    };
  }, [id, reloadKey]);

  const retryLoad = () => setReloadKey((key) => key + 1);

  const myReview = useMemo(
    () => (me ? reviews.find((r) => r.user_id === me.id) || null : null),
    [me, reviews]
  );

  useEffect(() => {
    if (myReview) {
      setReviewRating(Math.min(5, Math.max(1, Number(myReview.rating) || 0)));
      setReviewComment(myReview.comment || "");
    } else {
      setReviewRating(0);
      setReviewComment("");
    }
  }, [myReview?.id, myReview]);

  useEffect(() => {
    if (!me || !id) {
      setReviewEligible(false);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const bookings = await api.bookings.getMine();
        if (cancelled) return;
        const eligible = bookings.some(
          (b) =>
            b.package_id === Number(id) &&
            REVIEWABLE_BOOKING_STATUSES.includes((b.status || "").toLowerCase())
        );
        setReviewEligible(eligible);
      } catch {
        if (!cancelled) setReviewEligible(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [id, me]);

  const displayPkg = useMemo(() => {
    if (!pkg) return null;
    const coverImage = sanitizeImageSrc(pkg.image_url);
    const normalizedImages = (pkg.images || [])
      .map((image) => sanitizeImageSrc(image))
      .filter((image): image is string => Boolean(image));
    const galleryImages = Array.from(
      new Set([coverImage, ...normalizedImages].filter((image): image is string => Boolean(image)))
    );
    const primaryImage = galleryImages[0] || null;
    const secondaryImages = galleryImages.slice(1, 3);

    const seededServices = pkg.included_services?.length ? pkg.included_services : null;
    const realHighlights = (pkg.highlights || []).filter((item) => typeof item === "string" && item.trim());
    const displayTitle = getPackageDisplayTitle(pkg, language);
    const displayDescription = getPackageDisplayDescription(pkg, language);
    const displayDestination = getPackageDisplayDestination(pkg, language);

    return {
      ...pkg,
      title: displayTitle,
      description: displayDescription,
      destination: displayDestination,
      highlights: seededServices ?? realHighlights,
      images: galleryImages,
      primaryImage,
      secondaryImages,
    };
  }, [language, pkg]);

  const getReviewIdentity = (review: Review) => {
    const resolved =
      me && me.id === review.user_id
        ? {
            id: me.id,
            full_name: me.full_name || review.user?.full_name || null,
            avatar_url: me.avatar_url ?? review.user?.avatar_url ?? null,
          }
        : review.user || null;
    return {
      name: resolved?.full_name || t("details_review_user"),
      avatarUrl: resolved?.avatar_url || null,
    };
  };

  const starLabels = [
    t("reviews_star_1"),
    t("reviews_star_2"),
    t("reviews_star_3"),
    t("reviews_star_4"),
    t("reviews_star_5"),
  ];

  const reviewsAverage = useMemo(() => {
    if (reviews.length === 0) return null;
    const sum = reviews.reduce((acc, r) => acc + (Number(r.rating) || 0), 0);
    return Number((sum / reviews.length).toFixed(1));
  }, [reviews]);

  const reviewOverLimit = reviewComment.length > REVIEW_MAX_LENGTH;
  const reviewCharsRemaining = REVIEW_MAX_LENGTH - reviewComment.length;

  const submitReview = async () => {
    setReviewFeedback(null);
    if (!getStoredToken()) {
      router.push("/login");
      return;
    }
    if (!id) return;

    const safeRating = Math.min(5, Math.max(1, Math.round(Number(reviewRating) || 0)));
    if (!reviewRating || safeRating < 1) {
      setReviewFeedback({ type: "error", message: t("reviews_rating_required") });
      return;
    }
    const trimmedComment = reviewComment.trim();
    if (trimmedComment.length > REVIEW_MAX_LENGTH) {
      setReviewFeedback({ type: "error", message: t("reviews_comment_too_long", { max: REVIEW_MAX_LENGTH }) });
      return;
    }

    const wasEditing = Boolean(myReview);
    setReviewSubmitting(true);
    try {
      const saved = await api.packages.createReview(Number(id), safeRating, trimmedComment || null);
      if (saved?.is_hidden) {
        setReviewFeedback({ type: "error", message: t("reviews_pending_moderation") });
      } else {
        setReviewFeedback({
          type: "success",
          message: wasEditing ? t("reviews_update_success") : t("reviews_submit_success"),
        });
      }
      try {
        const fresh = await api.packages.getReviews(id);
        setReviews(fresh);
      } catch {
        setReviews((prev) => [saved, ...prev.filter((r) => r.user_id !== saved.user_id)]);
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : "";
      if (/booking required/i.test(message)) {
        setReviewFeedback({ type: "error", message: t("reviews_booking_required") });
      } else if (/not authenticated|unauthenticated|401/i.test(message)) {
        setReviewFeedback({ type: "error", message: t("reviews_login_required") });
      } else {
        setReviewFeedback({ type: "error", message: t("reviews_submit_error") });
      }
    } finally {
      setReviewSubmitting(false);
    }
  };

  const renderRatingField = () => (
    <fieldset className="border-0 p-0">
      <legend className="text-xs font-black uppercase tracking-[0.2em] text-gray-400">{t("reviews_your_rating")}</legend>
      <div className="mt-3 flex items-center gap-1" role="radiogroup" aria-label={t("reviews_your_rating")}>
        {[1, 2, 3, 4, 5].map((value) => (
          <button
            key={value}
            type="button"
            role="radio"
            aria-checked={reviewRating === value}
            aria-label={t("reviews_star_aria", { value })}
            onClick={() => setReviewRating(value)}
            className="rounded-lg p-1 transition focus:outline-none focus-visible:ring-2 focus-visible:ring-[#022A6B] focus-visible:ring-offset-2"
          >
            <svg
              className={`h-9 w-9 transition ${value <= reviewRating ? "text-amber-400" : "text-gray-300"}`}
              fill="currentColor"
              viewBox="0 0 24 24"
              aria-hidden="true"
            >
              <path d="M12 2.5l2.94 6.36 6.96.62-5.26 4.61 1.56 6.81L12 17.77l-6.2 3.13 1.56-6.81L2.1 9.48l6.96-.62L12 2.5z" />
            </svg>
          </button>
        ))}
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2 text-sm font-bold">
        <span className={reviewRating ? "text-[#022A6B]" : "text-gray-400"}>
          {reviewRating ? t("reviews_selected_rating", { rating: reviewRating }) : t("reviews_rating_required")}
        </span>
        {reviewRating ? (
          <span className="rounded-full bg-amber-50 px-3 py-1 text-xs font-black text-amber-600">
            {starLabels[reviewRating - 1]}
          </span>
        ) : null}
      </div>
    </fieldset>
  );

  const renderCommentField = () => (
    <label className="mt-6 block">
      <span className="text-xs font-black uppercase tracking-[0.2em] text-gray-400">{t("reviews_comment_label")}</span>
      <textarea
        value={reviewComment}
        onChange={(e) => setReviewComment(e.target.value)}
        rows={4}
        placeholder={t("reviews_comment_placeholder")}
        className={`mt-3 w-full resize-y rounded-2xl border bg-gray-50 px-4 py-3 font-medium text-gray-900 outline-none transition focus:bg-white ${
          reviewOverLimit ? "border-red-300 focus:border-red-400" : "border-gray-200 focus:border-[#022A6B]"
        }`}
      />
      <span className="mt-2 flex items-center justify-between text-xs font-bold">
        <span className={reviewOverLimit ? "text-red-600" : "text-gray-400"}>
          {t("reviews_chars_remaining", { count: Math.max(0, reviewCharsRemaining) })}
        </span>
        <span className={reviewOverLimit ? "text-red-600" : "text-gray-400"}>
          {reviewComment.length}/{REVIEW_MAX_LENGTH}
        </span>
      </span>
    </label>
  );

  const renderFeedback = () =>
    reviewFeedback ? (
      <p
        role="status"
        aria-live="polite"
        className={`mt-4 rounded-2xl px-4 py-3 text-sm font-bold ${
          reviewFeedback.type === "success"
            ? "bg-emerald-50 text-emerald-700"
            : "bg-red-50 text-red-600"
        }`}
      >
        {reviewFeedback.message}
      </p>
    ) : null;

  return (
    <div className="max-w-7xl mx-auto px-4 py-12">
      {status === "loading" ? (
        <div className="py-20 text-center font-bold text-gray-500">{t("common_loading")}</div>
      ) : status === "error" ? (
        <div className="py-20 text-center">
          <h1 className="text-2xl font-black mb-4 text-gray-900">{t("common_backend_offline")}</h1>
          <div className="flex flex-wrap items-center justify-center gap-4">
            <button
              type="button"
              onClick={retryLoad}
              className="rounded-2xl bg-blue-600 px-6 py-3 font-black text-white transition hover:bg-blue-700"
            >
              {t("common_try_again")}
            </button>
            <Link href="/" className="text-blue-600 hover:underline font-bold">
              {t("details_back_home")}
            </Link>
          </div>
        </div>
      ) : status !== "ready" || !displayPkg ? (
        <div className="py-20 text-center">
          <h1 className="text-2xl font-black mb-4 text-gray-900">{t("details_not_found_title")}</h1>
          <Link href="/" className="text-blue-600 hover:underline font-bold">
            {t("details_back_home")}
          </Link>
        </div>
      ) : (
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-12">
        {/* Left: Content */}
        <div className="min-w-0 lg:col-span-2">
          <nav className="mb-8 flex flex-wrap text-sm text-gray-500">
            <Link href="/" className="hover:text-blue-600">{t("common_home")}</Link>
            <span className="mx-2">/</span>
            <Link href={resultsHref} className="hover:text-blue-600">{t("details_breadcrumb_packages")}</Link>
            <span className="mx-2">/</span>
            <span className="font-medium text-gray-900">{displayPkg.title}</span>
          </nav>

          <div className="mb-4 flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
            <h1 className="min-w-0 break-words text-3xl font-extrabold text-gray-900 sm:text-4xl">{displayPkg.title}</h1>
            <button
              type="button"
              disabled={savingFavorite}
              onClick={() => {
                setSavingFavorite(true);
                void (async () => {
                  try {
                    const token = getStoredToken();
                    if (!token) {
                      const raw = localStorage.getItem("favorites");
                      const ids = raw ? (JSON.parse(raw) as number[]) : [];
                      const set = new Set(ids.filter((x) => typeof x === "number"));
                      if (set.has(displayPkg.id)) set.delete(displayPkg.id);
                      else set.add(displayPkg.id);
                      localStorage.setItem("favorites", JSON.stringify(Array.from(set)));
                      setFavorite(set.has(displayPkg.id));
                      return;
                    }
                    if (favorite) await api.favorites.remove(displayPkg.id);
                    else await api.favorites.add(displayPkg.id);
                    setFavorite(!favorite);
                  } finally {
                    setSavingFavorite(false);
                  }
                })();
              }}
              className={`w-full shrink-0 rounded-2xl border px-4 py-3 font-black transition-all sm:w-auto ${
                favorite ? "bg-red-50 text-red-600 border-red-100" : "bg-white text-gray-700 border-gray-200 hover:bg-gray-50"
              } ${savingFavorite ? "opacity-60 cursor-not-allowed" : ""}`}
              aria-label={favorite ? t("results_fav_remove") : t("results_fav_add")}
            >
              <span className="inline-flex items-center gap-2">
                <svg className="w-5 h-5" fill="currentColor" viewBox="0 0 24 24">
                  <path d="M4.318 6.318a4.5 4.5 0 000 6.364L12 20.364l7.682-7.682a4.5 4.5 0 00-6.364-6.364L12 7.636l-1.318-1.318a4.5 4.5 0 00-6.364 0z" />
                </svg>
                {favorite ? t("results_fav_remove") : t("results_fav_add")}
              </span>
            </button>
          </div>
          <div className="mb-8 flex flex-wrap items-center gap-3 sm:gap-4">
            {reviewsAverage !== null ? (
              <>
                <div className="flex items-center text-yellow-400">
                  {"★".repeat(5)}
                  <span className="ml-2 text-gray-900 font-bold">{reviewsAverage}</span>
                </div>
                <span className="text-gray-400">{t("details_reviews", { count: reviews.length })}</span>
              </>
            ) : (
              <span className="text-gray-500 font-medium">{t("reviews_none_title")}</span>
            )}
            <span className="text-gray-300">|</span>
            <span className="text-gray-600 font-medium">{displayPkg.destination}</span>
            <span className="text-gray-300">|</span>
            <span className="text-gray-600 font-medium">{t("details_duration", { days: displayPkg.duration_days })}</span>
          </div>

          {/* Image Gallery */}
          {displayPkg.primaryImage ? (
            <div className="mb-12 grid grid-cols-1 gap-4 md:grid-cols-2 md:h-[500px]">
              <div className="relative aspect-[16/10] overflow-hidden rounded-2xl shadow-lg md:h-full md:aspect-auto">
                <Image
                  src={displayPkg.primaryImage}
                  alt={displayPkg.title}
                  fill
                  className="object-cover"
                  sizes="(max-width: 768px) 100vw, 50vw"
                />
              </div>
              <div className="hidden h-full md:grid md:grid-rows-2 md:gap-4">
                {displayPkg.secondaryImages.map((imageSrc, index) => (
                  <div key={`${imageSrc}-${index}`} className="relative h-full rounded-2xl overflow-hidden shadow-lg">
                    <Image src={imageSrc} alt={displayPkg.title} fill className="object-cover" sizes="25vw" />
                  </div>
                ))}
              </div>
            </div>
          ) : null}

          <div className="prose prose-lg max-w-none mb-12">
            <h2 className="text-2xl font-bold mb-4">{t("details_about")}</h2>
            <p className="text-gray-600 leading-relaxed">{displayPkg.description}</p>
          </div>

          {displayPkg.highlights.length > 0 ? (
            <div className="mb-12">
              <h2 className="text-2xl font-bold mb-6">{t("details_included")}</h2>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {displayPkg.highlights.map((item, i) => (
                  <div key={i} className="flex items-center gap-3 p-4 bg-blue-50 rounded-xl">
                    <svg className="w-5 h-5 text-blue-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={3} d="M5 13l4 4L19 7" />
                    </svg>
                    <span className="font-semibold text-gray-700">{item}</span>
                  </div>
                ))}
              </div>
            </div>
          ) : null}

          {(displayPkg.excluded_services || []).length > 0 ? (
            <div className="mb-12">
              <h2 className="text-2xl font-bold mb-6">{t("details_excluded")}</h2>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {(displayPkg.excluded_services || []).map((item, i) => (
                  <div key={i} className="flex items-center gap-3 p-4 bg-red-50 rounded-xl">
                    <svg className="w-5 h-5 text-red-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={3} d="M6 18L18 6M6 6l12 12" />
                    </svg>
                    <span className="font-semibold text-gray-700">{item}</span>
                  </div>
                ))}
              </div>
            </div>
          ) : null}

          {displayPkg.agency ? (
            <div className="mb-12">
              <h2 className="text-2xl font-bold mb-4">{t("details_agency")}</h2>
              <div className="bg-white border border-gray-100 rounded-2xl p-6 shadow-sm">
                <p className="text-lg font-extrabold text-gray-900">{displayPkg.agency.name}</p>
                {displayPkg.agency.description ? (
                  <p className="text-gray-600 mt-2">{displayPkg.agency.description}</p>
                ) : null}
                <div className="mt-4 grid grid-cols-1 md:grid-cols-2 gap-3 text-sm">
                  {displayPkg.agency.website ? (
                    <a
                      href={displayPkg.agency.website}
                      target="_blank"
                      rel="noreferrer"
                      className="text-blue-600 font-bold hover:underline"
                    >
                      {t("details_agency_website")}
                    </a>
                  ) : null}
                  {displayPkg.agency.contact_email ? (
                    <a
                      href={`mailto:${displayPkg.agency.contact_email}`}
                      className="text-gray-700 font-bold hover:underline"
                    >
                      {t("details_agency_contact")}
                    </a>
                  ) : null}
                </div>
                <div className="mt-6">
                  <button
                    type="button"
                    disabled={startingChat}
                    onClick={() => {
                      const token = getStoredToken();
                      if (!token) {
                        router.push("/login");
                        return;
                      }
                      setStartingChat(true);
                      void (async () => {
                        try {
                          const conv = await api.messages.createConversation(displayPkg.agency!.id, displayPkg.id);
                          router.push(`/dashboard/messages?conversation=${conv.id}`);
                        } catch {
                          return;
                        } finally {
                          setStartingChat(false);
                        }
                      })();
                    }}
                    className={`w-full bg-gray-900 hover:bg-blue-600 text-white font-black py-4 rounded-2xl transition-all duration-300 shadow-lg ${
                      startingChat ? "opacity-60 cursor-not-allowed" : ""
                    }`}
                  >
                    {t("support_live_chat")}
                  </button>
                </div>
              </div>
            </div>
          ) : null}

          <div className="mb-12">
            <div className="mb-6 flex flex-wrap items-end justify-between gap-4">
              <h2 className="text-2xl font-bold">{t("details_reviews_section")}</h2>
              {reviewsAverage !== null ? (
                <div className="flex items-center gap-3 rounded-2xl bg-amber-50 px-4 py-2">
                  <span className="text-2xl font-black text-amber-500">{reviewsAverage}</span>
                  <div className="leading-tight">
                    <div className="text-amber-400" aria-hidden="true">
                      {Array.from({ length: 5 }).map((_, i) => (
                        <span key={i}>{i < Math.round(reviewsAverage) ? "★" : "☆"}</span>
                      ))}
                    </div>
                    <p className="text-xs font-bold text-amber-700">
                      {t("reviews_average")}
                      <span className="mx-1 text-amber-300">·</span>
                      {t("details_reviews", { count: reviews.length })}
                    </p>
                  </div>
                </div>
              ) : null}
            </div>

            {/* Review submission */}
            <div className="mb-6 rounded-2xl border border-gray-100 bg-white p-6 shadow-sm">
              {!me ? (
                <div className="flex flex-col items-start gap-4 sm:flex-row sm:items-center sm:justify-between">
                  <p className="font-bold text-gray-700">{t("reviews_login_required")}</p>
                  <Link
                    href="/login"
                    className="inline-flex shrink-0 items-center justify-center rounded-2xl bg-[#022A6B] px-5 py-3 text-sm font-black text-white transition hover:bg-[#0B4BB8]"
                  >
                    {t("reviews_login_cta")}
                  </Link>
                </div>
              ) : myReview || reviewEligible ? (
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    void submitReview();
                  }}
                >
                  <h3 className="text-xl font-black text-gray-900">
                    {myReview ? t("reviews_edit_heading") : t("reviews_rate_heading")}
                  </h3>
                  <p className="mt-1 text-sm font-medium text-gray-500">{t("reviews_rate_subtitle")}</p>

                  <div className="mt-5">{renderRatingField()}</div>
                  {renderCommentField()}
                  {renderFeedback()}

                  <button
                    type="submit"
                    disabled={reviewSubmitting || !reviewRating || reviewOverLimit}
                    className={`mt-5 inline-flex w-full items-center justify-center rounded-2xl px-6 py-3.5 text-sm font-black text-white transition sm:w-auto ${
                      reviewSubmitting || !reviewRating || reviewOverLimit
                        ? "cursor-not-allowed bg-gray-300"
                        : "bg-[#022A6B] hover:bg-[#0B4BB8]"
                    }`}
                  >
                    {reviewSubmitting
                      ? t("reviews_submitting")
                      : myReview
                        ? t("reviews_update")
                        : t("reviews_submit")}
                  </button>
                </form>
              ) : (
                <p className="font-bold text-gray-600">{t("reviews_booking_required")}</p>
              )}
            </div>

            {/* Reviews list */}
            {reviews.length === 0 ? (
              <div className="rounded-2xl border border-dashed border-gray-200 bg-white p-8 text-center">
                <p className="text-lg font-black text-gray-900">{t("reviews_none_title")}</p>
                <p className="mt-2 text-sm text-gray-500">{t("reviews_none_subtitle")}</p>
              </div>
            ) : (
              <div className="space-y-4">
                {reviews.slice(0, 3).map((r) => {
                  const identity = getReviewIdentity(r);
                  const isMine = Boolean(me && r.user_id === me.id);
                  return (
                    <div key={r.id} className="bg-white border border-gray-100 rounded-2xl p-6">
                      <div className="flex items-start justify-between gap-4">
                        <div className="flex items-center gap-3 min-w-0">
                          {identity.avatarUrl ? (
                            <Image src={identity.avatarUrl} alt={identity.name} width={44} height={44} className="w-11 h-11 rounded-2xl object-cover" />
                          ) : (
                            <div className="w-11 h-11 rounded-2xl bg-gray-900 text-white flex items-center justify-center font-black shrink-0">
                              {identity.name.charAt(0)}
                            </div>
                          )}
                          <div className="min-w-0">
                            <p className="truncate font-bold text-gray-900">
                              {identity.name}
                              {isMine ? (
                                <span className="ml-2 rounded-full bg-blue-50 px-2 py-0.5 text-[11px] font-black text-blue-600">
                                  {t("reviews_your_review_badge")}
                                </span>
                              ) : null}
                            </p>
                            <p className="text-xs font-medium text-gray-400">{formatReviewDate(r.created_at, language)}</p>
                          </div>
                        </div>
                        <div className="shrink-0 text-right">
                          <div className="text-amber-400" aria-hidden="true">
                            {Array.from({ length: 5 }).map((_, i) => (
                              <span key={i}>{i < Math.round(Number(r.rating) || 0) ? "★" : "☆"}</span>
                            ))}
                          </div>
                          <p className="text-xs font-bold text-gray-400">{r.rating}/5</p>
                        </div>
                      </div>
                      {r.comment ? <p className="mt-3 whitespace-pre-line text-gray-600">{r.comment}</p> : null}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>

        {/* Right: Booking Card */}
        <div className="lg:col-span-1">
          <BookingForm pkg={displayPkg} />
        </div>
      </div>
      )}
    </div>
  );
}
