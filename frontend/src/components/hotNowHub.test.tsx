import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import HotNowHub from "@/components/HotNowHub";
import { demoMarketplaceCompanies, demoMarketplacePackages } from "@/lib/demoMarketplaceData";
import type { MarketplaceAgency, MarketplacePackage } from "@/lib/marketplace";

const mocks = vi.hoisted(() => ({
  packagesGetAll: vi.fn(),
  agenciesGetAll: vi.fn(),
  getTrending: vi.fn(),
  getTopRated: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    packages: { getAll: mocks.packagesGetAll },
    agencies: { getAll: mocks.agenciesGetAll },
    recommendations: {
      getTrending: mocks.getTrending,
      getTop_rated: mocks.getTopRated,
    },
  },
  getStoredToken: () => null,
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn() }),
  usePathname: () => "/hot-now",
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

vi.mock("@/context/LanguageContext", () => ({
  useLanguage: () => ({
    language: "en" as const,
    t: (key: string, params?: Record<string, string | number>) => {
      if (!params) return key;
      return Object.entries(params).reduce((acc, [k, v]) => acc.split(`{${k}}`).join(String(v)), key);
    },
    formatCurrency: (amount: number) => `${amount} AZN`,
  }),
}));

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
  makePackage({
    id: 101,
    title: "Live Rome Escape",
    destination: "Rome",
    country: "Italy",
    price: 900,
    agency_id: 7,
    discount_price: 1200,
  }),
  makePackage({
    id: 202,
    title: "Live Baku Weekend",
    destination: "Baku",
    country: "Azerbaijan",
    price: 400,
    agency_id: 8,
  }),
];

const demoPackageIds = new Set(demoMarketplacePackages.map((pkg) => `/details/${pkg.id}`));
const demoCompanyIds = new Set(demoMarketplaceCompanies.map((agency) => `/marketplace/company/${agency.id}`));

function detailLinks() {
  return Array.from(document.querySelectorAll('a[href^="/details/"]')).map((el) => el.getAttribute("href"));
}

function companyLinks() {
  return Array.from(document.querySelectorAll('a[href^="/marketplace/company/"]')).map((el) =>
    el.getAttribute("href")
  );
}

function resetApiToLiveData() {
  mocks.packagesGetAll.mockResolvedValue(livePackages);
  mocks.agenciesGetAll.mockResolvedValue(liveAgencies);
  mocks.getTrending.mockResolvedValue([]);
  mocks.getTopRated.mockResolvedValue([]);
}

beforeEach(() => {
  vi.resetAllMocks();
  resetApiToLiveData();
});

afterEach(() => {
  cleanup();
});

describe("HotNowHub - live data only", () => {
  it("renders live API packages, agencies and deals without demo records", async () => {
    render(<HotNowHub mode="full" />);

    // Real destinations surface in the trending section.
    expect(await screen.findByText("Rome")).toBeTruthy();
    expect(screen.getByText("Baku")).toBeTruthy();

    // Real packages surface in the recent/deals sections.
    expect(screen.getAllByText("Live Rome Escape").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Live Baku Weekend").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Live Agency Seven").length).toBeGreaterThan(0);

    // No demo package or agency identifiers leak into navigation links.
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

  it("shows a loading state while the real API request is pending", async () => {
    mocks.packagesGetAll.mockReturnValue(new Promise(() => {}));
    mocks.agenciesGetAll.mockReturnValue(new Promise(() => {}));

    render(<HotNowHub mode="compact" />);

    expect(await screen.findByText("common_loading")).toBeTruthy();
  });
});

describe("HotNowHub - empty results", () => {
  it("shows an empty state with no fabricated packages when the API succeeds with no records", async () => {
    mocks.packagesGetAll.mockResolvedValue([]);
    mocks.agenciesGetAll.mockResolvedValue([]);

    render(<HotNowHub mode="compact" />);

    expect(await screen.findByText("marketplace_empty_packages_title")).toBeTruthy();
    expect(screen.getByText("marketplace_empty_packages_subtitle")).toBeTruthy();
    expect(screen.queryByText("common_backend_offline")).toBeNull();
    expect(detailLinks().length).toBe(0);
    expect(companyLinks().length).toBe(0);
  });
});

describe("HotNowHub - API errors", () => {
  it("shows an error state with a retry option when the API fails, without leaking errors", async () => {
    mocks.packagesGetAll.mockRejectedValue(new Error("internal stack trace leak"));
    mocks.agenciesGetAll.mockRejectedValue(new Error("internal stack trace leak"));

    render(<HotNowHub mode="compact" />);

    expect(await screen.findByText("common_backend_offline")).toBeTruthy();
    expect(screen.getByRole("button", { name: "common_try_again" })).toBeTruthy();
    expect(document.body.textContent).not.toContain("internal stack trace leak");
    expect(screen.queryByText("marketplace_empty_packages_title")).toBeNull();
    expect(detailLinks().length).toBe(0);
  });

  it("retries the request and renders live data after a failure", async () => {
    const user = userEvent.setup();

    mocks.packagesGetAll.mockRejectedValueOnce(new Error("boom")).mockResolvedValue(livePackages);
    mocks.agenciesGetAll.mockRejectedValueOnce(new Error("boom")).mockResolvedValue(liveAgencies);

    render(<HotNowHub mode="compact" />);

    await screen.findByText("common_backend_offline");
    expect(mocks.packagesGetAll).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "common_try_again" }));

    expect(await screen.findByText("Rome")).toBeTruthy();
    expect(mocks.packagesGetAll).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("common_backend_offline")).toBeNull();
  });
});
