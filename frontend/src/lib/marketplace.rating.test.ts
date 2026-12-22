import { describe, expect, it } from "vitest";

import {
  buildCompanySummaries,
  getAgencyRating,
  getAgencyReviewCount,
  getPackagePopularityScore,
  getPackageRating,
  getPackageReviewCount,
} from "@/lib/marketplace";
import type { MarketplaceAgency, MarketplacePackage, RankingMaps } from "@/lib/marketplace";

function makeAgency(id: number, name: string): MarketplaceAgency {
  return { id, name, description: `${name} description`, status: "approved" };
}

function makePackage(
  overrides: Partial<MarketplacePackage> & Pick<MarketplacePackage, "id" | "agency_id">
): MarketplacePackage {
  return {
    title: `Package ${overrides.id}`,
    description: "description",
    price: 500,
    status: "active",
    destination: "Somewhere",
    country: "Somewhere",
    city: "Somewhere",
    duration_days: 4,
    capacity: 10,
    image_url: "https://example.com/image.jpg",
    ...overrides,
  };
}

const emptyRankings: RankingMaps = { trendingRanks: new Map(), topRatedRanks: new Map() };

describe("marketplace rating helpers — no fabricated ratings (R10 / M6)", () => {
  it("returns null rating and count when a package has no review data", () => {
    const pkg = makePackage({ id: 1, agency_id: 7 });

    expect(getPackageRating(pkg)).toBeNull();
    expect(getPackageReviewCount(pkg)).toBeNull();
  });

  it("returns the real rating and count when the package has review data", () => {
    const pkg = makePackage({ id: 2, agency_id: 7, marketplace_rating: 4.5, marketplace_review_count: 12 });

    expect(getPackageRating(pkg)).toBe(4.5);
    expect(getPackageReviewCount(pkg)).toBe(12);
  });

  it("never invents a value for absent or non-finite data", () => {
    const nonFinite = makePackage({
      id: 3,
      agency_id: 7,
      marketplace_rating: Number.NaN,
      marketplace_review_count: Number.POSITIVE_INFINITY,
    });

    expect(getPackageRating(nonFinite)).toBeNull();
    expect(getPackageReviewCount(nonFinite)).toBeNull();
  });

  it("clamps a rating into the 1..5 range instead of returning an outlier", () => {
    const high = makePackage({ id: 4, agency_id: 7, marketplace_rating: 9.7 });
    const low = makePackage({ id: 5, agency_id: 7, marketplace_rating: 0.2 });
    const negativeCount = makePackage({ id: 6, agency_id: 7, marketplace_review_count: -3 });

    expect(getPackageRating(high)).toBe(5);
    expect(getPackageRating(low)).toBe(1);
    expect(getPackageReviewCount(negativeCount)).toBe(0);
  });

  it("never emits the previously fabricated 4.8 rating or 124 review count", () => {
    const pkg = makePackage({ id: 7, agency_id: 7 });

    expect(getPackageRating(pkg)).not.toBe(4.8);
    expect(getPackageReviewCount(pkg)).not.toBe(124);
    expect(getPackageRating(pkg)).toBeNull();
    expect(getPackageReviewCount(pkg)).toBeNull();
  });
});

describe("marketplace agency rating aggregation", () => {
  it("returns null agency rating and count when no package has review data", () => {
    const agency = makeAgency(7, "Agency Seven");
    const packages = [makePackage({ id: 1, agency_id: 7 }), makePackage({ id: 2, agency_id: 7 })];

    expect(getAgencyRating(agency, packages, emptyRankings)).toBeNull();
    expect(getAgencyReviewCount(agency, packages, emptyRankings)).toBeNull();
  });

  it("averages only the packages that have real ratings", () => {
    const agency = makeAgency(7, "Agency Seven");
    const packages = [
      makePackage({ id: 1, agency_id: 7, marketplace_rating: 4, marketplace_review_count: 3 }),
      makePackage({ id: 2, agency_id: 7, marketplace_rating: 5, marketplace_review_count: 2 }),
      // No reviews: must not drag the average down nor add to the count.
      makePackage({ id: 3, agency_id: 7 }),
    ];

    expect(getAgencyRating(agency, packages, emptyRankings)).toBe(4.5);
    expect(getAgencyReviewCount(agency, packages, emptyRankings)).toBe(5);
  });

  it("prefers the agency-level rating over per-package aggregation when present", () => {
    const agency: MarketplaceAgency = {
      ...makeAgency(7, "Agency Seven"),
      marketplace_rating: 4.9,
      marketplace_review_count: 40,
    };
    const packages = [makePackage({ id: 1, agency_id: 7, marketplace_rating: 3, marketplace_review_count: 1 })];

    expect(getAgencyRating(agency, packages, emptyRankings)).toBe(4.9);
    expect(getAgencyReviewCount(agency, packages, emptyRankings)).toBe(40);
  });
});

describe("buildCompanySummaries — no fabricated aggregate ratings", () => {
  it("produces null rating and count for agencies whose packages have no reviews", () => {
    const agencyMap = new Map<number, MarketplaceAgency>([[7, makeAgency(7, "Agency Seven")]]);
    const packages = [makePackage({ id: 1, agency_id: 7 }), makePackage({ id: 2, agency_id: 7 })];

    const [summary] = buildCompanySummaries(agencyMap, packages, emptyRankings, "en");

    expect(summary.rating).toBeNull();
    expect(summary.reviewCount).toBeNull();
    expect(summary.packageCount).toBe(2);
  });

  it("uses real ratings and counts when present", () => {
    const agencyMap = new Map<number, MarketplaceAgency>([[7, makeAgency(7, "Agency Seven")]]);
    const packages = [
      makePackage({ id: 1, agency_id: 7, marketplace_rating: 4, marketplace_review_count: 2 }),
      makePackage({ id: 2, agency_id: 7, marketplace_rating: 5, marketplace_review_count: 3 }),
    ];

    const [summary] = buildCompanySummaries(agencyMap, packages, emptyRankings, "en");

    expect(summary.rating).toBe(4.5);
    expect(summary.reviewCount).toBe(5);
  });
});

describe("getPackagePopularityScore", () => {
  it("treats missing review data as zero instead of fabricating it", () => {
    const pkg = makePackage({ id: 1, agency_id: 7, capacity: 10 });

    // 0 rating * 30 + 0 reviews + 0 trend + capacity 10.
    expect(getPackagePopularityScore(pkg, emptyRankings)).toBe(10);
  });

  it("adds real rating and review data to the score", () => {
    const pkg = makePackage({ id: 1, agency_id: 7, capacity: 10, marketplace_rating: 4, marketplace_review_count: 5 });

    // 4 * 30 + 5 + 0 + 10 = 135.
    expect(getPackagePopularityScore(pkg, emptyRankings)).toBe(135);
  });
});
