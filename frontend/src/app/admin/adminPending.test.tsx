import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import AdminTabPage from "@/app/admin/[tab]/page";
import type { Package as ApiPackage } from "@/lib/api";

const mocks = vi.hoisted(() => ({
  getAll: vi.fn(),
  listPending: vi.fn(),
  approve: vi.fn(),
  reject: vi.fn(),
  setStatus: vi.fn(),
  duplicate: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  removePackage: vi.fn(),
  confirm: vi.fn(),
  alert: vi.fn(),
  tCalls: [] as Array<{ key: string; params?: Record<string, string | number> }>,
}));

vi.mock("@/lib/api", () => ({
  api: {
    packages: {
      getAll: mocks.getAll,
      listPending: mocks.listPending,
      approve: mocks.approve,
      reject: mocks.reject,
      setStatus: mocks.setStatus,
      duplicate: mocks.duplicate,
      create: mocks.create,
      update: mocks.update,
      delete: mocks.removePackage,
    },
  },
  getStoredToken: () => "test-token",
  getStoredTokenPayload: () => ({ role: "admin", id: 1 }),
  clearSessionToken: vi.fn().mockResolvedValue(undefined),
  broadcastLogout: vi.fn(),
  markSessionExpired: vi.fn(),
  isAuthErrorMessage: () => false,
}));

vi.mock("next/navigation", () => ({
  useParams: () => ({ tab: "packages" }),
  usePathname: () => "/admin/packages",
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

const pendingPackage: ApiPackage = {
  id: 11,
  title: "Pending Rome",
  description: "A pending package",
  price: 900,
  status: "pending",
  base_currency: "USD",
  city: "Rome",
  country: "Italy",
  destination: "Rome",
  capacity: 10,
  duration_days: 4,
  image_url: "https://example.com/rome.jpg",
  images: ["https://example.com/rome.jpg"],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
  agency_id: 7,
  agency: { id: 7, name: "Wander Co", contact_email: "hi@wander.co" },
};

function rejectButtons() {
  return screen.getAllByRole("button", { name: "admin_pending_reject" });
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.tCalls.length = 0;
  mocks.getAll.mockResolvedValue([]);
  mocks.listPending.mockResolvedValue([pendingPackage]);
  mocks.approve.mockResolvedValue({ ...pendingPackage, status: "active" });
  mocks.reject.mockResolvedValue({ ...pendingPackage, status: "rejected" });
  mocks.confirm.mockReturnValue(true);
  vi.stubGlobal("confirm", mocks.confirm);
  vi.stubGlobal("alert", mocks.alert);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Admin pending packages queue - rendering", () => {
  it("shows a loading state while the queue is fetched", () => {
    mocks.listPending.mockReturnValue(new Promise(() => {}));

    render(<AdminTabPage />);

    expect(screen.getAllByText("common_loading").length).toBeGreaterThan(0);
  });

  it("shows an empty state when there are no pending packages", async () => {
    mocks.listPending.mockResolvedValue([]);

    render(<AdminTabPage />);

    expect(await screen.findByText("admin_pending_empty", {}, { timeout: 4000 })).toBeTruthy();
  });

  it("shows an error notice when the queue fails to load", async () => {
    mocks.listPending.mockRejectedValue(new Error("boom"));

    render(<AdminTabPage />);

    expect(await screen.findByText("admin_pending_failed", {}, { timeout: 4000 })).toBeTruthy();
  });

  it("shows package details, agency information and the image", async () => {
    render(<AdminTabPage />);

    await waitFor(() => expect(screen.getByText("Pending Rome")).toBeTruthy(), { timeout: 4000 });

    expect(screen.getByText("#11")).toBeTruthy();
    expect(screen.getByText(/Rome • Italy/)).toBeTruthy();
    expect(screen.getByText(/Wander Co/)).toBeTruthy();
    expect(screen.getByText(/hi@wander\.co/)).toBeTruthy();
    expect(screen.getByAltText("Pending Rome")).toBeTruthy();
    expect(screen.getByRole("button", { name: "admin_pending_approve" })).toBeTruthy();
  });
});

describe("Admin pending packages queue - approval", () => {
  it("approves a package and refreshes the queue", async () => {
    const user = userEvent.setup();
    mocks.listPending.mockResolvedValueOnce([pendingPackage]).mockResolvedValueOnce([]);

    render(<AdminTabPage />);

    await waitFor(() => expect(screen.getByText("Pending Rome")).toBeTruthy(), { timeout: 4000 });

    await user.click(screen.getByRole("button", { name: "admin_pending_approve" }));

    await waitFor(() => expect(mocks.approve).toHaveBeenCalledWith(11));
    expect(await screen.findByText("admin_pending_approve_success")).toBeTruthy();
    await waitFor(() => expect(mocks.listPending.mock.calls.length).toBeGreaterThanOrEqual(2));
    await waitFor(() => expect(screen.getByText("admin_pending_empty")).toBeTruthy());
  });
});

describe("Admin pending packages queue - rejection", () => {
  it("requires a rejection reason before rejecting", async () => {
    const user = userEvent.setup();

    render(<AdminTabPage />);

    await waitFor(() => expect(screen.getByText("Pending Rome")).toBeTruthy(), { timeout: 4000 });

    await user.click(rejectButtons()[0]);
    expect(await screen.findByText("admin_pending_reject_title")).toBeTruthy();

    await user.click(rejectButtons().at(-1) as HTMLElement);

    expect(await screen.findByText("admin_pending_reject_reason_required")).toBeTruthy();
    expect(mocks.reject).not.toHaveBeenCalled();
  });

  it("rejects a package with a reason and refreshes the queue", async () => {
    const user = userEvent.setup();
    mocks.listPending.mockResolvedValueOnce([pendingPackage]).mockResolvedValueOnce([]);

    render(<AdminTabPage />);

    await waitFor(() => expect(screen.getByText("Pending Rome")).toBeTruthy(), { timeout: 4000 });

    await user.click(rejectButtons()[0]);
    await screen.findByText("admin_pending_reject_title");

    await user.type(
      screen.getByPlaceholderText("admin_pending_reject_reason_ph"),
      "Photos are missing"
    );
    await user.click(rejectButtons().at(-1) as HTMLElement);

    await waitFor(() => expect(mocks.reject).toHaveBeenCalledWith(11, "Photos are missing"));
    expect(await screen.findByText("admin_pending_reject_success")).toBeTruthy();
    await waitFor(() => expect(mocks.listPending.mock.calls.length).toBeGreaterThanOrEqual(2));
  });

  it("shows an error notice when the rejection request fails", async () => {
    const user = userEvent.setup();
    mocks.reject.mockRejectedValueOnce(new Error("Rejection is not allowed"));

    render(<AdminTabPage />);

    await waitFor(() => expect(screen.getByText("Pending Rome")).toBeTruthy(), { timeout: 4000 });

    await user.click(rejectButtons()[0]);
    await screen.findByText("admin_pending_reject_title");
    await user.type(screen.getByPlaceholderText("admin_pending_reject_reason_ph"), "No inventory");
    await user.click(rejectButtons().at(-1) as HTMLElement);

    expect(await screen.findByText("Rejection is not allowed")).toBeTruthy();
  });
});

describe("Admin pending packages queue - cancel", () => {
  it("closes the rejection dialog without calling the API", async () => {
    const user = userEvent.setup();

    render(<AdminTabPage />);

    await waitFor(() => expect(screen.getByText("Pending Rome")).toBeTruthy(), { timeout: 4000 });

    await user.click(rejectButtons()[0]);
    await screen.findByText("admin_pending_reject_title");

    await user.click(screen.getByRole("button", { name: "admin_pending_cancel" }));

    await waitFor(() => expect(screen.queryByText("admin_pending_reject_title")).toBeNull());
    expect(mocks.reject).not.toHaveBeenCalled();
  });
});

describe("Admin pending packages queue - accessibility of row actions", () => {
  it("keeps both Approve and Reject available per pending row", async () => {
    render(<AdminTabPage />);

    await waitFor(() => expect(screen.getByText("Pending Rome")).toBeTruthy(), { timeout: 4000 });

    expect(screen.getByRole("button", { name: "admin_pending_approve" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "admin_pending_reject" })).toBeTruthy();
  });
});
