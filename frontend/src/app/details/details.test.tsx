import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import PackageDetailsPage from "@/app/details/[id]/page";
import { demoMarketplacePackages } from "@/lib/demoMarketplaceData";
import type { MarketplacePackage } from "@/lib/marketplace";

const mocks = vi.hoisted(() => ({
  params: { id: "42" } as { id?: string },
  getOne: vi.fn(),
  getReviews: vi.fn(),
  favoritesList: vi.fn(),
  bookingsGetMine: vi.fn(),
  tCalls: [] as Array<{ key: string; params?: Record<string, string | number> }>,
}));

vi.mock("@/lib/api", () => ({
  api: {
    packages: {
      getOne: mocks.getOne,
      getReviews: mocks.getReviews,
      createReview: vi.fn(),
    },
    favorites: { list: mocks.favoritesList, add: vi.fn(), remove: vi.fn() },
    bookings: { getMine: mocks.bookingsGetMine },
    messages: { createConversation: vi.fn() },
  },
  getStoredToken: () => null,
}));

vi.mock("next/navigation", () => ({
  useParams: () => mocks.params,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn() }),
  usePathname: () => "/details/42",
  useSearchParams: () => new URLSearchParams(),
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

vi.mock("@/hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ authReady: true, user: null, isLoggedIn: false }),
}));

vi.mock("@/components/BookingForm", () => ({
  default: ({ pkg }: { pkg: { id: number; title: string } }) => (
    <div data-testid="booking-form">{`booking-form:${pkg.id}:${pkg.title}`}</div>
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
      currency: "AZN" as const,
      t,
      formatPackageMoney: (pkg: { price?: number }) => `$${pkg?.price ?? 0}`,
      getPackagePriceAmount: (pkg: { price?: number }) => pkg?.price ?? 0,
      formatCurrency: (amount: number) => `${amount} AZN`,
    }),
  };
});

function makePackage(
  overrides: Partial<MarketplacePackage> & Pick<MarketplacePackage, "id" | "title">
): MarketplacePackage {
  return {
    description: `${overrides.title} description`,
    price: 500,
    status: "active",
    destination: "Rome",
    country: "Italy",
    city: "Rome",
    duration_days: 4,
    capacity: 10,
    image_url: "https://example.com/rome.jpg",
    agency_id: 7,
    ...overrides,
  };
}

const realPackage = makePackage({
  id: 42,
  title: "Real Rome Escape",
  description: "A genuine API package",
  highlights: ["Local guide", "Breakfast included"],
  images: ["https://example.com/rome-2.jpg"],
  agency: {
    id: 7,
    name: "Real Agency",
    description: "Live agency",
    website: "https://agency.example.com",
    contact_email: "hi@agency.example.com",
  },
});

function resetApiToRealData() {
  mocks.getOne.mockResolvedValue(realPackage);
  mocks.getReviews.mockResolvedValue([]);
  mocks.favoritesList.mockResolvedValue([]);
  mocks.bookingsGetMine.mockResolvedValue([]);
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.tCalls.length = 0;
  mocks.params = { id: "42" };
  resetApiToRealData();
});

afterEach(() => {
  cleanup();
});

describe("Package details page - real API data", () => {
  it("loads and renders the real package returned by the API", async () => {
    render(<PackageDetailsPage />);

    expect((await screen.findAllByText("Real Rome Escape")).length).toBeGreaterThan(0);
    expect(screen.getByText("A genuine API package")).toBeTruthy();
    expect(screen.getByText("Local guide")).toBeTruthy();
    expect(screen.getByText("Real Agency")).toBeTruthy();
    expect(screen.getByTestId("booking-form")).toBeTruthy();
    expect(screen.queryByText("common_backend_offline")).toBeNull();
    expect(screen.queryByText("details_not_found_title")).toBeNull();
  });

  it("fetches the package using the route id", async () => {
    mocks.params = { id: "42" };

    render(<PackageDetailsPage />);
    await screen.findAllByText("Real Rome Escape");

    expect(mocks.getOne).toHaveBeenCalledWith("42");
    expect(mocks.getReviews).toHaveBeenCalledWith("42");
    expect(mocks.getOne).toHaveBeenCalledTimes(1);
  });

  it("shows a loading state while the request is in flight", async () => {
    let resolvePackage!: (value: MarketplacePackage) => void;
    mocks.getOne.mockReturnValue(
      new Promise<MarketplacePackage>((resolve) => {
        resolvePackage = resolve;
      })
    );
    mocks.getReviews.mockResolvedValue([]);

    render(<PackageDetailsPage />);

    expect(screen.getByText("common_loading")).toBeTruthy();
    expect(screen.queryByTestId("booking-form")).toBeNull();

    resolvePackage(realPackage);

    expect((await screen.findAllByText("Real Rome Escape")).length).toBeGreaterThan(0);
    expect(screen.queryByText("common_loading")).toBeNull();
  });
});

describe("Package details page - not found and invalid ids", () => {
  it("shows a not-found state when the backend reports the package is missing", async () => {
    mocks.getOne.mockRejectedValue(new Error("Package not found"));

    render(<PackageDetailsPage />);

    expect(await screen.findByText("details_not_found_title")).toBeTruthy();
    expect(screen.queryByTestId("booking-form")).toBeNull();
    expect(screen.queryByText("common_backend_offline")).toBeNull();
  });

  it("does not call the API and does not fabricate content for an invalid id", async () => {
    mocks.params = { id: "not-a-number" };

    render(<PackageDetailsPage />);

    expect(await screen.findByText("details_not_found_title")).toBeTruthy();
    expect(mocks.getOne).not.toHaveBeenCalled();
    expect(mocks.getReviews).not.toHaveBeenCalled();
    expect(screen.queryByTestId("booking-form")).toBeNull();
  });
});

describe("Package details page - backend errors", () => {
  it("shows a backend error state and retries successfully", async () => {
    const user = userEvent.setup();
    mocks.getOne.mockRejectedValueOnce(new Error("Failed to fetch")).mockResolvedValue(realPackage);

    render(<PackageDetailsPage />);

    expect(await screen.findByText("common_backend_offline")).toBeTruthy();
    expect(screen.getByRole("button", { name: "common_try_again" })).toBeTruthy();
    expect(mocks.getOne).toHaveBeenCalledTimes(1);
    expect(document.body.textContent).not.toContain("Failed to fetch");

    await user.click(screen.getByRole("button", { name: "common_try_again" }));

    expect((await screen.findAllByText("Real Rome Escape")).length).toBeGreaterThan(0);
    expect(mocks.getOne).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("common_backend_offline")).toBeNull();
  });
});

describe("Package details page - no demo fallback", () => {
  it("never renders demo packages when the request fails", async () => {
    mocks.params = { id: "999999" };
    mocks.getOne.mockRejectedValue(new Error("Package not found"));

    render(<PackageDetailsPage />);

    await screen.findByText("details_not_found_title");

    for (const demoPackage of demoMarketplacePackages) {
      expect(screen.queryByText(demoPackage.title)).toBeNull();
    }
    expect(screen.queryByTestId("booking-form")).toBeNull();
  });
});
