import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import MarketplacePage from "@/app/marketplace/page";
import { demoMarketplaceCompanies, demoMarketplacePackages } from "@/lib/demoMarketplaceData";
import type { MarketplaceAgency, MarketplacePackage } from "@/lib/marketplace";

const mocks = vi.hoisted(() => ({
  packagesGetAll: vi.fn(),
  agenciesGetAll: vi.fn(),
  getTrending: vi.fn(),
  getTopRated: vi.fn(),
  favoritesList: vi.fn(),
  tCalls: [] as Array<{ key: string; params?: Record<string, string | number> }>,
}));

vi.mock("@/lib/api", () => ({
  api: {
    packages: { getAll: mocks.packagesGetAll },
    agencies: { getAll: mocks.agenciesGetAll },
    recommendations: {
      getTrending: mocks.getTrending,
      getTop_rated: mocks.getTopRated,
    },
    favorites: { list: mocks.favoritesList },
  },
  getStoredToken: () => null,
}));

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn() }),
  usePathname: () => "/marketplace",
  useParams: () => ({}),
}));

vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href?: unknown; children?: ReactNode }) => (
    <a href={typeof href === "string" ? href : String(href ?? "")} {...rest}>
      {children}
    </a>
  ),
}));

vi.mock("next/image", () => ({
  default: ({ src, alt }: { src?: unknown; alt?: string }) => (
    <img src={typeof src === "string" ? src : ""} alt={alt ?? ""} />
  ),
}));

vi.mock("@/context/LanguageContext", () => {
  const t = (key: string, params?: Record<string, string | number>) => {
    mocks.tCalls.push({ key, params });
    if (!params) return key;
    return Object.entries(params).reduce((acc, [k, v]) => acc.split(`{${k}}`).join(String(v)), key);
  };

  return {
    useLanguage: () => ({
      language: "en" as const,
      t,
      formatPackageMoney: (pkg: { price?: number }) => `$${pkg?.price ?? 0}`,
      getPackagePriceAmount: (pkg: { price?: number }) => pkg?.price ?? 0,
      formatCurrency: (amount: number) => `${amount} AZN`,
    }),
  };
});

function makeAgency(id: number, name: string): MarketplaceAgency {
  return { id, name, description: `${name} description`, status: "approved" };
}

function makePackage(
  overrides: Partial<MarketplacePackage> & Pick<MarketplacePackage, "id" | "title" | "agency_id">
): MarketplacePackage {
  return {
    description: `${overrides.title} description`,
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

const liveAgencies: MarketplaceAgency[] = [makeAgency(7, "Live Agency Seven"), makeAgency(8, "Live Agency Eight")];

const livePackages: MarketplacePackage[] = [
  makePackage({ id: 101, title: "Live Rome Escape", destination: "Rome", country: "Italy", price: 900, agency_id: 7 }),
  makePackage({ id: 202, title: "Live Baku Weekend", destination: "Baku", country: "Azerbaijan", price: 400, agency_id: 8 }),
];

const demoPackageIds = new Set(demoMarketplacePackages.map((pkg) => `/details/${pkg.id}`));
const demoCompanyIds = new Set(demoMarketplaceCompanies.map((agency) => `/marketplace/company/${agency.id}`));

function detailLinks() {
  return Array.from(document.querySelectorAll('a[href^="/details/"]')).map((el) => el.getAttribute("href"));
}

function companyLinks() {
  return Array.from(document.querySelectorAll('a[href^="/marketplace/company/"]')).map((el) => el.getAttribute("href"));
}

function resetApiToLiveData() {
  mocks.packagesGetAll.mockResolvedValue(livePackages);
  mocks.agenciesGetAll.mockResolvedValue(liveAgencies);
  mocks.getTrending.mockResolvedValue([]);
  mocks.getTopRated.mockResolvedValue([]);
  mocks.favoritesList.mockResolvedValue([]);
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.tCalls.length = 0;
  resetApiToLiveData();
});

afterEach(() => {
  cleanup();
});

describe("Marketplace page - live data only", () => {
  it("renders live API packages and companies without any demo records", async () => {
    render(<MarketplacePage />);

    expect(await screen.findByText("Live Rome Escape")).toBeTruthy();
    expect(screen.getByText("Live Baku Weekend")).toBeTruthy();
    expect(screen.getAllByText("Live Agency Seven").length).toBeGreaterThan(0);

    for (const demoPkg of demoMarketplacePackages) {
      expect(screen.queryByText(demoPkg.title)).toBeNull();
    }

    const hrefs = detailLinks();
    expect(hrefs).toContain("/details/101");
    expect(hrefs).toContain("/details/202");
    for (const href of hrefs) {
      expect(demoPackageIds.has(href ?? "")).toBe(false);
    }

    const companies = companyLinks();
    expect(companies).toContain("/marketplace/company/7");
    expect(companies).toContain("/marketplace/company/8");
    for (const href of companies) {
      expect(demoCompanyIds.has(href ?? "")).toBe(false);
    }
  });

  it("uses the real backend package id for details navigation", async () => {
    render(<MarketplacePage />);

    await screen.findByText("Live Rome Escape");

    const links = screen.getAllByRole("link", { name: "marketplace_view_details" });
    const hrefs = links.map((el) => el.getAttribute("href"));

    expect(hrefs).toContain("/details/101");
    expect(hrefs).toContain("/details/202");
    for (const href of hrefs) {
      expect(href).toMatch(/^\/details\/\d+$/);
      expect(demoPackageIds.has(href ?? "")).toBe(false);
    }
  });

  it("shows an empty state when the API succeeds with no records", async () => {
    mocks.packagesGetAll.mockResolvedValue([]);
    mocks.agenciesGetAll.mockResolvedValue([]);

    render(<MarketplacePage />);

    expect(await screen.findByText("marketplace_empty_packages_title")).toBeTruthy();
    expect(screen.getByText("marketplace_empty_packages_subtitle")).toBeTruthy();
    expect(screen.getByText("marketplace_empty_companies_title")).toBeTruthy();
    expect(screen.queryByText("common_backend_offline")).toBeNull();
    expect(detailLinks().length).toBe(0);
  });
});

describe("Marketplace page - error handling and retry", () => {
  it("shows an error state with a retry option when the API fails", async () => {
    mocks.packagesGetAll.mockRejectedValueOnce(new Error("internal stack trace leak"));
    mocks.agenciesGetAll.mockRejectedValueOnce(new Error("internal stack trace leak"));

    render(<MarketplacePage />);

    expect((await screen.findAllByText("common_backend_offline")).length).toBeGreaterThan(0);
    expect(screen.getAllByRole("button", { name: "common_try_again" }).length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toContain("internal stack trace leak");
    expect(screen.queryByText("marketplace_empty_packages_title")).toBeNull();
  });

  it("retries the request and renders live data after a failure", async () => {
    const user = userEvent.setup();

    mocks.packagesGetAll.mockRejectedValueOnce(new Error("boom")).mockResolvedValue(livePackages);
    mocks.agenciesGetAll.mockRejectedValueOnce(new Error("boom")).mockResolvedValue(liveAgencies);

    render(<MarketplacePage />);

    await screen.findAllByText("common_backend_offline");
    expect(mocks.packagesGetAll).toHaveBeenCalledTimes(1);

    await user.click(screen.getAllByRole("button", { name: "common_try_again" })[0]);

    expect(await screen.findByText("Live Rome Escape")).toBeTruthy();
    expect(mocks.packagesGetAll).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("common_backend_offline")).toBeNull();
  });
});

describe("Marketplace page - search, filter and sort regression", () => {
  it("filters packages by destination", async () => {
    const user = userEvent.setup();
    render(<MarketplacePage />);

    await screen.findByText("Live Rome Escape");

    await user.type(screen.getByPlaceholderText("search_where"), "Rome");

    await waitFor(() => {
      expect(screen.queryByText("Live Baku Weekend")).toBeNull();
    });
    expect(screen.getByText("Live Rome Escape")).toBeTruthy();
    expect(new Set(detailLinks())).toEqual(new Set(["/details/101"]));
  });

  it("filters packages by package name search", async () => {
    const user = userEvent.setup();
    render(<MarketplacePage />);

    await screen.findByText("Live Rome Escape");

    await user.click(screen.getByRole("button", { name: /marketplace_more_filters/ }));
    await user.type(screen.getByPlaceholderText("marketplace_filter_package_name_placeholder"), "Baku");

    await waitFor(() => {
      expect(screen.queryByText("Live Rome Escape")).toBeNull();
    });
    expect(screen.getByText("Live Baku Weekend")).toBeTruthy();
  });

  it("sorts packages by ascending price", async () => {
    const user = userEvent.setup();
    render(<MarketplacePage />);

    await screen.findByText("Live Rome Escape");

    await user.click(screen.getByRole("button", { name: /marketplace_more_filters/ }));

    const sortSelect = screen
      .getAllByRole("combobox")
      .find((el) => within(el).queryByRole("option", { name: "marketplace_sort_price_asc" }) !== null);
    expect(sortSelect).toBeTruthy();

    await user.selectOptions(sortSelect as HTMLSelectElement, "price_asc");

    await waitFor(() => {
      const hrefs = screen
        .getAllByRole("link", { name: "marketplace_view_details" })
        .map((el) => el.getAttribute("href"));
      expect(hrefs[0]).toBe("/details/202");
    });
  });
});

describe("Marketplace page - review ratings (R10 / M6)", () => {
  it("shows a localized 'no reviews yet' state instead of fabricated ratings or counts", async () => {
    render(<MarketplacePage />);

    await screen.findByText("Live Rome Escape");

    // Packages/companies without review data render the honest empty state.
    expect(screen.getAllByText("reviews_none_title").length).toBeGreaterThan(0);
    // The previously fabricated fallbacks must never appear.
    expect(screen.queryByText("4.8")).toBeNull();
    expect(screen.queryByText("124")).toBeNull();
    expect(screen.queryByText("★")).toBeNull();
  });

  it("shows the real average rating and review count for packages that have reviews", async () => {
    mocks.packagesGetAll.mockResolvedValue([
      makePackage({
        id: 101,
        title: "Rated Rome",
        destination: "Rome",
        country: "Italy",
        price: 900,
        agency_id: 7,
        marketplace_rating: 4.5,
        marketplace_review_count: 12,
      }),
    ]);

    render(<MarketplacePage />);

    await screen.findByText("Rated Rome");

    // Real rating is rendered (package card and company card).
    expect(screen.getAllByText("4.5").length).toBeGreaterThan(0);
    // No fabricated empty state for a package that does have reviews.
    expect(screen.queryByText("reviews_none_title")).toBeNull();

    // The review count is wired from the real data, not synthesized.
    const reviewCountCalls = mocks.tCalls.filter(
      (call) => call.key === "details_reviews" && call.params?.count === 12
    );
    expect(reviewCountCalls.length).toBeGreaterThan(0);
    const fabricatedCountCalls = mocks.tCalls.filter(
      (call) => call.key === "details_reviews" && call.params?.count === 124
    );
    expect(fabricatedCountCalls.length).toBe(0);
  });
});

function makePaginatedPackages(): MarketplacePackage[] {
  const list: MarketplacePackage[] = [];
  for (let id = 1; id <= 30; id += 1) {
    const isBaku = id > 20;
    list.push(
      makePackage({
        id,
        title: `Pkg ${id}`,
        destination: isBaku ? "Baku" : "Rome",
        country: isBaku ? "Azerbaijan" : "Italy",
        city: isBaku ? "Baku" : "Rome",
        price: 400 + id,
        agency_id: 7,
      })
    );
  }
  return list;
}

function detailCardCount() {
  return screen.queryAllByRole("link", { name: "marketplace_view_details" }).length;
}

function lastShowingCountCall() {
  return [...mocks.tCalls].reverse().find((call) => call.key === "marketplace_showing_count");
}

describe("Marketplace page - client-side load more", () => {
  it("initially renders only the first page of filtered packages", async () => {
    mocks.packagesGetAll.mockResolvedValue(makePaginatedPackages());

    render(<MarketplacePage />);

    await screen.findByText("Pkg 1");
    expect(detailCardCount()).toBe(12);
    expect(screen.getByRole("button", { name: "common_load_more" })).toBeTruthy();
    expect(lastShowingCountCall()?.params).toEqual({ visible: 12, total: 30 });
  });

  it("reveals the next 12 packages on each click and then hides the control", async () => {
    const user = userEvent.setup();
    mocks.packagesGetAll.mockResolvedValue(makePaginatedPackages());

    render(<MarketplacePage />);
    await screen.findByText("Pkg 1");

    await user.click(screen.getByRole("button", { name: "common_load_more" }));
    await waitFor(() => expect(detailCardCount()).toBe(24));
    expect(lastShowingCountCall()?.params).toEqual({ visible: 24, total: 30 });

    await user.click(screen.getByRole("button", { name: "common_load_more" }));
    await waitFor(() => expect(detailCardCount()).toBe(30));
    expect(lastShowingCountCall()?.params).toEqual({ visible: 30, total: 30 });
    expect(screen.queryByRole("button", { name: "common_load_more" })).toBeNull();
  });

  it("hides the control when every package already fits on one page", async () => {
    mocks.packagesGetAll.mockResolvedValue(makePaginatedPackages().slice(0, 5));

    render(<MarketplacePage />);

    await screen.findByText("Pkg 1");
    expect(detailCardCount()).toBe(5);
    expect(screen.queryByRole("button", { name: "common_load_more" })).toBeNull();
  });

  it("resets the visible count to the first page when a filter changes", async () => {
    const user = userEvent.setup();
    mocks.packagesGetAll.mockResolvedValue(makePaginatedPackages());

    render(<MarketplacePage />);
    await screen.findByText("Pkg 1");

    await user.click(screen.getByRole("button", { name: "common_load_more" }));
    await waitFor(() => expect(detailCardCount()).toBe(24));

    await user.type(screen.getByPlaceholderText("search_where"), "Baku");

    await waitFor(() => expect(detailCardCount()).toBe(10));
    expect(lastShowingCountCall()?.params).toEqual({ visible: 10, total: 10 });
    expect(screen.queryByRole("button", { name: "common_load_more" })).toBeNull();
  });

  it("shows the empty state and no load more control when filters match nothing", async () => {
    const user = userEvent.setup();
    mocks.packagesGetAll.mockResolvedValue(makePaginatedPackages());

    render(<MarketplacePage />);
    await screen.findByText("Pkg 1");

    await user.type(screen.getByPlaceholderText("search_where"), "Atlantis");

    await waitFor(() => expect(screen.getByText("marketplace_empty_packages_title")).toBeTruthy());
    expect(detailCardCount()).toBe(0);
    expect(screen.queryByRole("button", { name: "common_load_more" })).toBeNull();
  });
});
