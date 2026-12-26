import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import PackageAvailabilityEditor from "@/components/PackageAvailabilityEditor";
import type { PackageAvailabilityEntry } from "@/lib/api";

const mocks = vi.hoisted(() => ({
  getAvailability: vi.fn(),
  upsertAvailability: vi.fn(),
  deleteAvailability: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    packages: {
      getAvailability: mocks.getAvailability,
      upsertAvailability: mocks.upsertAvailability,
      deleteAvailability: mocks.deleteAvailability,
    },
  },
}));

vi.mock("@/context/LanguageContext", () => {
  const t = (key: string, params?: Record<string, string | number>) => {
    if (!params) return key;
    return Object.entries(params).reduce((acc, [k, v]) => acc.split(`{${k}}`).join(String(v)), key);
  };
  return { useLanguage: () => ({ language: "en" as const, t }) };
});

const TODAY = new Date().toISOString().slice(0, 10);

function entry(overrides: Partial<PackageAvailabilityEntry> & Pick<PackageAvailabilityEntry, "date">): PackageAvailabilityEntry {
  return {
    id: 1,
    package_id: 42,
    is_blocked: false,
    capacity_override: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function rowFor(date: string): HTMLElement {
  const cell = screen.getByText(date);
  const row = cell.closest("tr");
  if (!row) throw new Error(`No row for ${date}`);
  return row as HTMLElement;
}

function renderEditor() {
  const onClose = vi.fn();
  const utils = render(
    <PackageAvailabilityEditor isOpen onClose={onClose} packageId={42} packageTitle="Sunny Escape" />
  );
  return { ...utils, onClose };
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.getAvailability.mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
});

describe("PackageAvailabilityEditor", () => {
  it("shows a loading state while availability resolves", () => {
    mocks.getAvailability.mockReturnValue(new Promise(() => {}));
    renderEditor();
    expect(screen.getByText("common_loading")).toBeTruthy();
  });

  it("loads the window and renders rows for each date", async () => {
    renderEditor();
    await waitFor(() => expect(mocks.getAvailability).toHaveBeenCalledWith(42, TODAY, expect.any(String)));
    expect(await screen.findByText(TODAY)).toBeTruthy();
    expect(screen.getAllByRole("checkbox").length).toBe(30);
  });

  it("blocks a date and saves it through the API", async () => {
    const user = userEvent.setup();
    mocks.upsertAvailability.mockResolvedValue(
      entry({ date: TODAY, is_blocked: true, capacity_override: null })
    );
    renderEditor();
    await screen.findByText(TODAY);

    await user.click(screen.getByLabelText(`agency_package_availability_th_blocked ${TODAY}`));
    await user.click(within(rowFor(TODAY)).getByRole("button", { name: "agency_package_availability_save" }));

    await waitFor(() => expect(mocks.upsertAvailability).toHaveBeenCalledWith(42, TODAY, true, null));
    expect(await screen.findByText("agency_package_availability_saved")).toBeTruthy();
  });

  it("saves a capacity override value", async () => {
    const user = userEvent.setup();
    mocks.upsertAvailability.mockResolvedValue(
      entry({ date: TODAY, is_blocked: false, capacity_override: 8 })
    );
    renderEditor();
    await screen.findByText(TODAY);

    await user.type(screen.getByLabelText(`agency_package_availability_th_capacity ${TODAY}`), "8");
    await user.click(within(rowFor(TODAY)).getByRole("button", { name: "agency_package_availability_save" }));

    await waitFor(() => expect(mocks.upsertAvailability).toHaveBeenCalledWith(42, TODAY, false, 8));
  });

  it("rejects a negative capacity override without calling the API", async () => {
    const user = userEvent.setup();
    renderEditor();
    await screen.findByText(TODAY);

    await user.type(screen.getByLabelText(`agency_package_availability_th_capacity ${TODAY}`), "-5");
    await user.click(within(rowFor(TODAY)).getByRole("button", { name: "agency_package_availability_save" }));

    expect(await screen.findByText("agency_package_availability_save_failed")).toBeTruthy();
    expect(mocks.upsertAvailability).not.toHaveBeenCalled();
  });

  it("deletes a persisted entry", async () => {
    const user = userEvent.setup();
    mocks.getAvailability.mockResolvedValue([entry({ date: TODAY, is_blocked: true, capacity_override: 3 })]);
    mocks.deleteAvailability.mockResolvedValue({ message: "Deleted" });
    renderEditor();
    await screen.findByText(TODAY);

    await user.click(within(rowFor(TODAY)).getByRole("button", { name: "agency_package_availability_delete" }));

    await waitFor(() => expect(mocks.deleteAvailability).toHaveBeenCalledWith(42, TODAY));
    expect(await screen.findByText("agency_package_availability_deleted")).toBeTruthy();
    expect(within(rowFor(TODAY)).queryByRole("button", { name: "agency_package_availability_delete" })).toBeNull();
  });

  it("shows an error state when loading fails", async () => {
    mocks.getAvailability.mockRejectedValue(new Error("boom"));
    renderEditor();
    expect(await screen.findByText("boom")).toBeTruthy();
  });

  it("surfaces a save error from the API", async () => {
    const user = userEvent.setup();
    mocks.upsertAvailability.mockRejectedValue(new Error("Cross-agency access denied"));
    renderEditor();
    await screen.findByText(TODAY);

    await user.click(within(rowFor(TODAY)).getByRole("button", { name: "agency_package_availability_save" }));

    expect(await screen.findByText("Cross-agency access denied")).toBeTruthy();
  });

  it("does not render when closed", () => {
    render(
      <PackageAvailabilityEditor isOpen={false} onClose={vi.fn()} packageId={42} packageTitle="Sunny Escape" />
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(mocks.getAvailability).not.toHaveBeenCalled();
  });
});
