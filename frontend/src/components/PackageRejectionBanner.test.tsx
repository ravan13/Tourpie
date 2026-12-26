import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import PackageRejectionBanner from "@/components/PackageRejectionBanner";

const mocks = vi.hoisted(() => ({
  getModeration: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    packages: {
      getModeration: mocks.getModeration,
    },
  },
}));

vi.mock("@/context/LanguageContext", () => {
  const t = (key: string) => key;
  return { useLanguage: () => ({ language: "en" as const, t }) };
});

beforeEach(() => {
  vi.resetAllMocks();
});

afterEach(() => {
  cleanup();
});

describe("PackageRejectionBanner", () => {
  it("fetches the moderation record for the package", async () => {
    mocks.getModeration.mockResolvedValue({
      package_id: 4,
      status: "rejected",
      rejection_reason: "Photos are missing",
      rejected_at: "2026-01-02T10:00:00Z",
    });

    render(<PackageRejectionBanner packageId={4} />);

    expect(await screen.findByText("Photos are missing")).toBeTruthy();
    expect(mocks.getModeration).toHaveBeenCalledWith(4);
  });

  it("shows a loading placeholder before the reason resolves", () => {
    mocks.getModeration.mockReturnValue(new Promise(() => {}));
    render(<PackageRejectionBanner packageId={4} />);
    expect(screen.getByText("common_loading")).toBeTruthy();
  });

  it("falls back to the missing label when no reason is present", async () => {
    mocks.getModeration.mockResolvedValue({
      package_id: 4,
      status: "rejected",
      rejection_reason: null,
      rejected_at: null,
    });

    render(<PackageRejectionBanner packageId={4} />);

    await waitFor(() => expect(screen.getByText("agency_packages_rejection_reason_missing")).toBeTruthy());
  });

  it("does not leak anything when the moderation request fails", async () => {
    mocks.getModeration.mockRejectedValue(new Error("Not allowed"));

    render(<PackageRejectionBanner packageId={4} />);

    await waitFor(() => expect(screen.getByText("agency_packages_rejection_reason_missing")).toBeTruthy());
  });
});
