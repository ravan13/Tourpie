import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import AgencyTabPage from "@/app/agency/[tab]/page";
import type { Package as ApiPackage } from "@/lib/api";

const mocks = vi.hoisted(() => ({
  listMyAgency: vi.fn(),
  submitForReview: vi.fn(),
  setStatus: vi.fn(),
  duplicate: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  removePackage: vi.fn(),
  getAll: vi.fn(),
  getModeration: vi.fn(),
  getAvailability: vi.fn(),
  upsertAvailability: vi.fn(),
  deleteAvailability: vi.fn(),
  confirm: vi.fn(),
  alert: vi.fn(),
  tCalls: [] as Array<{ key: string; params?: Record<string, string | number> }>,
}));

vi.mock("@/lib/api", () => ({
  api: {
    packages: {
      listMyAgency: mocks.listMyAgency,
      submitForReview: mocks.submitForReview,
      setStatus: mocks.setStatus,
      duplicate: mocks.duplicate,
      create: mocks.create,
      update: mocks.update,
      delete: mocks.removePackage,
      getAll: mocks.getAll,
      getModeration: mocks.getModeration,
      getAvailability: mocks.getAvailability,
      upsertAvailability: mocks.upsertAvailability,
      deleteAvailability: mocks.deleteAvailability,
    },
  },
  getStoredToken: () => "test-token",
  getStoredTokenPayload: () => ({ role: "agency", agency_id: 7 }),
  clearSessionToken: vi.fn().mockResolvedValue(undefined),
  broadcastLogout: vi.fn(),
  markSessionExpired: vi.fn(),
  isAuthErrorMessage: () => false,
}));

vi.mock("next/navigation", () => ({
  useParams: () => ({ tab: "packages" }),
  usePathname: () => "/agency/packages",
  useSearchParams: () => new URLSearchParams(),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn() }),
}));

vi.mock("next/link", () => ({
  default: ({ href, children, prefetch, ...rest }: { href?: unknown; children?: ReactNode; prefetch?: unknown }) => {
    void prefetch;
    return (
      <a href={typeof href === "string" ? href : String(href ?? "")} {...rest}>
        {children}
      </a>
    );
  },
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

function makePackage(overrides: Partial<ApiPackage> & Pick<ApiPackage, "id" | "title" | "status">): ApiPackage {
  return {
    description: `${overrides.title} description`,
    price: 500,
    destination: "Somewhere",
    country: "Somewhere",
    city: "Somewhere",
    duration_days: 4,
    capacity: 10,
    image_url: "https://example.com/image.jpg",
    agency_id: 7,
    ...overrides,
  };
}

const allSixStatuses: ApiPackage[] = [
  makePackage({ id: 1, title: "Draft Trip", status: "draft" }),
  makePackage({ id: 2, title: "Pending Trip", status: "pending" }),
  makePackage({ id: 3, title: "Active Trip", status: "active" }),
  makePackage({ id: 4, title: "Rejected Trip", status: "rejected", rejection_reason: "Photos are missing" }),
  makePackage({ id: 5, title: "Expired Trip", status: "expired" }),
  makePackage({ id: 6, title: "Archived Trip", status: "archived" }),
];

function rowFor(title: string): HTMLElement {
  const cell = screen.getByText(title);
  const row = cell.closest("tr");
  if (!row) throw new Error(`No table row found for "${title}"`);
  return row as HTMLElement;
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.tCalls.length = 0;
  mocks.listMyAgency.mockResolvedValue(allSixStatuses);
  mocks.submitForReview.mockResolvedValue(makePackage({ id: 1, title: "Draft Trip", status: "pending" }));
  mocks.getModeration.mockImplementation((id: number) =>
    Promise.resolve({
      package_id: id,
      status: "rejected",
      rejection_reason: id === 4 ? "Photos are missing" : null,
      rejected_at: "2026-01-02T10:00:00Z",
    })
  );
  mocks.getAvailability.mockResolvedValue([]);
  mocks.confirm.mockReturnValue(true);
  vi.stubGlobal("confirm", mocks.confirm);
  vi.stubGlobal("alert", mocks.alert);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Agency package panel - status display", () => {
  it("renders all six package statuses with the correct badge", async () => {
    render(<AgencyTabPage />);

    await waitFor(() => expect(screen.getByText("Draft Trip")).toBeTruthy(), { timeout: 4000 });

    const expectations: Array<[string, string]> = [
      ["Draft Trip", "package_status_draft"],
      ["Pending Trip", "package_status_pending"],
      ["Active Trip", "package_status_active"],
      ["Rejected Trip", "package_status_rejected"],
      ["Expired Trip", "package_status_expired"],
      ["Archived Trip", "package_status_archived"],
    ];

    for (const [title, key] of expectations) {
      expect(within(rowFor(title)).getByText(key)).toBeTruthy();
    }
  });

  it("shows the rejection reason for rejected packages", async () => {
    render(<AgencyTabPage />);

    await waitFor(() => expect(screen.getByText("Rejected Trip")).toBeTruthy(), { timeout: 4000 });

    const row = rowFor("Rejected Trip");
    expect(await within(row).findByText(/agency_packages_rejection_reason/)).toBeTruthy();
    expect(await within(row).findByText("Photos are missing")).toBeTruthy();
    expect(mocks.getModeration).toHaveBeenCalledWith(4);
  });

  it("only fetches moderation details for rejected packages", async () => {
    render(<AgencyTabPage />);

    await waitFor(() => expect(screen.getByText("Rejected Trip")).toBeTruthy(), { timeout: 4000 });
    await waitFor(() => expect(mocks.getModeration).toHaveBeenCalled());

    const calledIds = mocks.getModeration.mock.calls.map((call) => call[0]);
    expect(calledIds).toEqual([4]);
  });
});

describe("Agency package panel - submission", () => {
  it("offers Submit for Review for draft and rejected packages only", async () => {
    render(<AgencyTabPage />);

    await waitFor(() => expect(screen.getByText("Draft Trip")).toBeTruthy(), { timeout: 4000 });

    expect(within(rowFor("Draft Trip")).getByRole("button", { name: "agency_packages_submit_for_review" })).toBeTruthy();
    expect(within(rowFor("Rejected Trip")).getByRole("button", { name: "agency_packages_submit_for_review" })).toBeTruthy();
    expect(within(rowFor("Active Trip")).queryByRole("button", { name: "agency_packages_submit_for_review" })).toBeNull();
    expect(within(rowFor("Pending Trip")).queryByRole("button", { name: "agency_packages_submit_for_review" })).toBeNull();
  });

  it("submits a draft package for review and refreshes the panel", async () => {
    const user = userEvent.setup();
    render(<AgencyTabPage />);

    await waitFor(() => expect(screen.getByText("Draft Trip")).toBeTruthy(), { timeout: 4000 });
    const callsBefore = mocks.listMyAgency.mock.calls.length;

    await user.click(within(rowFor("Draft Trip")).getByRole("button", { name: "agency_packages_submit_for_review" }));

    await waitFor(() => expect(mocks.submitForReview).toHaveBeenCalledWith(1));
    expect(await screen.findByText("agency_packages_submit_success")).toBeTruthy();
    await waitFor(() => expect(mocks.listMyAgency.mock.calls.length).toBeGreaterThan(callsBefore));
  });

  it("shows an error notice when submission fails", async () => {
    const user = userEvent.setup();
    mocks.submitForReview.mockRejectedValueOnce(new Error("Only drafts can be submitted"));

    render(<AgencyTabPage />);

    await waitFor(() => expect(screen.getByText("Draft Trip")).toBeTruthy(), { timeout: 4000 });

    await user.click(within(rowFor("Draft Trip")).getByRole("button", { name: "agency_packages_submit_for_review" }));

    expect(await screen.findByText("Only drafts can be submitted")).toBeTruthy();
  });
});

describe("Agency package panel - no direct activation", () => {
  it("does not expose an active option when creating a package", async () => {
    const user = userEvent.setup();
    render(<AgencyTabPage />);

    await waitFor(() => expect(screen.getByText("Draft Trip")).toBeTruthy(), { timeout: 4000 });

    await user.click(screen.getByRole("button", { name: "admin_create_package" }));

    const modalStatusSelect = screen
      .getAllByRole("combobox")
      .find(
        (el) =>
          within(el).queryByRole("option", { name: "package_status_archived" }) &&
          within(el).queryByRole("option", { name: "package_status_active" }) === null
      );

    expect(modalStatusSelect).toBeTruthy();
    expect(within(modalStatusSelect as HTMLElement).queryByRole("option", { name: "package_status_active" })).toBeNull();
    expect(within(modalStatusSelect as HTMLElement).getByRole("option", { name: "package_status_draft" })).toBeTruthy();
  });

  it("never requests a direct activation status change from the agency panel", async () => {
    render(<AgencyTabPage />);

    await waitFor(() => expect(screen.getByText("Draft Trip")).toBeTruthy(), { timeout: 4000 });

    const activeCalls = mocks.setStatus.mock.calls.filter(
      (call) => (call[1] as { status?: string } | undefined)?.status === "active"
    );
    expect(activeCalls).toHaveLength(0);
  });
});

describe("Agency package panel - loading and empty states", () => {
  it("shows a loading state before the packages resolve", () => {
    mocks.listMyAgency.mockReturnValue(new Promise(() => {}));

    render(<AgencyTabPage />);

    expect(screen.getByText("common_loading")).toBeTruthy();
  });

  it("shows an empty state when the agency has no packages", async () => {
    mocks.listMyAgency.mockResolvedValue([]);

    render(<AgencyTabPage />);

    expect(await screen.findByText("admin_no_packages", {}, { timeout: 4000 })).toBeTruthy();
    expect(screen.getByText("admin_create_first_listing")).toBeTruthy();
  });
});

describe("Agency package panel - package availability editor", () => {
  it("opens the package-specific availability editor from a row", async () => {
    const user = userEvent.setup();
    render(<AgencyTabPage />);

    await waitFor(() => expect(screen.getByText("Draft Trip")).toBeTruthy(), { timeout: 4000 });

    await user.click(
      within(rowFor("Draft Trip")).getByRole("button", { name: "agency_packages_manage_availability" })
    );

    expect(
      await screen.findByRole("dialog", { name: "agency_package_availability_title" })
    ).toBeTruthy();
    await waitFor(() =>
      expect(mocks.getAvailability).toHaveBeenCalledWith(1, expect.any(String), expect.any(String))
    );
    expect(mocks.getAvailability).not.toHaveBeenCalledWith(7, expect.anything(), expect.anything());
  });
});
