import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import PackageModal from "@/components/PackageModal";

const mocks = vi.hoisted(() => ({
  create: vi.fn(),
  update: vi.fn(),
  uploadsFile: vi.fn(),
  alert: vi.fn(),
  tCalls: [] as Array<{ key: string; params?: Record<string, string | number> }>,
}));

vi.mock("@/lib/api", () => ({
  api: {
    packages: {
      create: mocks.create,
      update: mocks.update,
    },
    uploads: {
      file: mocks.uploadsFile,
    },
  },
  getStoredToken: () => "test-token",
  clearSessionToken: vi.fn().mockResolvedValue(undefined),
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
    useLanguage: () => ({ language: "en" as const, t }),
  };
});

function makeFile(name: string, type: string, content = "binary") {
  return new File([content], name, { type });
}

function renderModal() {
  const onClose = vi.fn();
  const onSuccess = vi.fn();
  const utils = render(
    <PackageModal isOpen onClose={onClose} onSuccess={onSuccess} agencyId={7} />
  );
  return { ...utils, onClose, onSuccess };
}

function fileInput(container: HTMLElement): HTMLInputElement {
  const input = container.querySelector('input[type="file"]');
  if (!input) throw new Error("file input not found");
  return input as HTMLInputElement;
}

function imageSrcs(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll("img")).map((img) => img.getAttribute("src") || "");
}

async function fillRequiredFields(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByPlaceholderText("package_modal_placeholder_title"), "Sunny Escape");
  await user.type(screen.getByPlaceholderText("package_modal_placeholder_description"), "A lovely trip");
  await user.type(screen.getByPlaceholderText("package_modal_placeholder_destination"), "Baku");
}

function submitButton(): HTMLButtonElement {
  return screen.getByRole("button", { name: "package_modal_submit_create" }) as HTMLButtonElement;
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.tCalls.length = 0;
  vi.stubGlobal("alert", mocks.alert);
  mocks.uploadsFile.mockResolvedValue({
    url: "https://cdn.example.com/uploads/packages/7/cover.png",
    file_url: "https://cdn.example.com/uploads/packages/7/cover.png",
  });
  mocks.create.mockResolvedValue({ id: 1 });
  mocks.update.mockResolvedValue({ id: 1 });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("PackageModal - secure package image upload", () => {
  it("uploads files through the upload API with the package_image purpose", async () => {
    const user = userEvent.setup();
    const { container } = renderModal();

    const file = makeFile("cover.png", "image/png");
    await user.upload(fileInput(container), file);

    await waitFor(() => expect(mocks.uploadsFile).toHaveBeenCalledTimes(1));
    expect(mocks.uploadsFile.mock.calls[0][0]).toBe(file);
    expect(mocks.uploadsFile.mock.calls[0][1]).toBe("package_image");
  });

  it("stores the returned URL (never a base64 data URL)", async () => {
    const user = userEvent.setup();
    const { container } = renderModal();

    await user.upload(fileInput(container), makeFile("cover.png", "image/png"));

    await waitFor(() =>
      expect(imageSrcs(container)).toContain("https://cdn.example.com/uploads/packages/7/cover.png")
    );
    expect(imageSrcs(container).some((src) => src.startsWith("data:"))).toBe(false);
  });

  it("reports an error when the upload fails", async () => {
    const user = userEvent.setup();
    mocks.uploadsFile.mockRejectedValueOnce(new Error("boom"));
    const { container } = renderModal();

    await user.upload(fileInput(container), makeFile("cover.png", "image/png"));

    expect(await screen.findByText("package_modal_error_upload_failed")).toBeTruthy();
    expect(imageSrcs(container).some((src) => src.includes("uploads/packages"))).toBe(false);
  });

  it("shows an upload progress/loading state and blocks submission while uploading", async () => {
    const user = userEvent.setup();
    let resolveUpload!: (value: { url: string; file_url: string }) => void;
    mocks.uploadsFile.mockReturnValue(
      new Promise((resolve) => {
        resolveUpload = resolve;
      })
    );
    const { container } = renderModal();

    await user.upload(fileInput(container), makeFile("cover.png", "image/png"));

    expect(await screen.findByText("package_modal_uploading")).toBeTruthy();
    expect(submitButton().disabled).toBe(true);

    resolveUpload({
      url: "https://cdn.example.com/uploads/packages/7/cover.png",
      file_url: "https://cdn.example.com/uploads/packages/7/cover.png",
    });

    await waitFor(() => expect(screen.queryByText("package_modal_uploading")).toBeNull());
    expect(submitButton().disabled).toBe(false);
  });

  it("preserves image ordering and supports removal", async () => {
    const user = userEvent.setup();
    mocks.uploadsFile
      .mockResolvedValueOnce({ url: "https://cdn.example.com/uploads/packages/7/a.png", file_url: "a" })
      .mockResolvedValueOnce({ url: "https://cdn.example.com/uploads/packages/7/b.png", file_url: "b" });
    const { container } = renderModal();

    await user.upload(fileInput(container), [
      makeFile("a.png", "image/png"),
      makeFile("b.png", "image/png"),
    ]);

    await waitFor(() => expect(imageSrcs(container)).toHaveLength(2));
    expect(imageSrcs(container)).toEqual([
      "https://cdn.example.com/uploads/packages/7/a.png",
      "https://cdn.example.com/uploads/packages/7/b.png",
    ]);

    // Move the first image to the right; ordering swaps.
    await user.click(screen.getAllByLabelText("package_modal_aria_move_right")[0]);
    expect(imageSrcs(container)).toEqual([
      "https://cdn.example.com/uploads/packages/7/b.png",
      "https://cdn.example.com/uploads/packages/7/a.png",
    ]);

    // Remove the now-first image.
    await user.click(screen.getAllByLabelText("package_modal_aria_remove")[0]);
    expect(imageSrcs(container)).toEqual(["https://cdn.example.com/uploads/packages/7/a.png"]);
  });
});

describe("PackageModal - included and excluded services", () => {
  it("submits added included and excluded service items", async () => {
    const user = userEvent.setup();
    const { container, onSuccess } = renderModal();

    await fillRequiredFields(user);
    await user.upload(fileInput(container), makeFile("cover.png", "image/png"));
    await waitFor(() => expect(mocks.uploadsFile).toHaveBeenCalledTimes(1));

    const includedInput = screen.getByPlaceholderText("package_modal_placeholder_included_services");
    const excludedInput = screen.getByPlaceholderText("package_modal_placeholder_excluded_services");
    const addButtons = screen.getAllByRole("button", { name: "package_modal_button_add_service" });

    await user.type(includedInput, "Breakfast");
    await user.click(addButtons[0]);
    await user.type(includedInput, "Airport transfer");
    await user.click(addButtons[0]);

    await user.type(excludedInput, "Flights");
    await user.click(addButtons[1]);

    await user.click(submitButton());

    await waitFor(() => expect(mocks.create).toHaveBeenCalledTimes(1));
    const payload = mocks.create.mock.calls[0][0] as {
      included_services?: string[];
      excluded_services?: string[];
      images?: string[];
    };
    expect(payload.included_services).toEqual(["Breakfast", "Airport transfer"]);
    expect(payload.excluded_services).toEqual(["Flights"]);
    expect(onSuccess).toHaveBeenCalled();
  });

  it("removes an individual service item before submitting", async () => {
    const user = userEvent.setup();
    const { container } = renderModal();

    await fillRequiredFields(user);
    await user.upload(fileInput(container), makeFile("cover.png", "image/png"));
    await waitFor(() => expect(mocks.uploadsFile).toHaveBeenCalledTimes(1));

    const includedInput = screen.getByPlaceholderText("package_modal_placeholder_included_services");
    const addButtons = screen.getAllByRole("button", { name: "package_modal_button_add_service" });

    await user.type(includedInput, "Breakfast");
    await user.click(addButtons[0]);
    await user.type(includedInput, "Lunch");
    await user.click(addButtons[0]);

    // Two chips rendered; remove the first.
    expect(screen.getByText("Breakfast")).toBeTruthy();
    expect(screen.getByText("Lunch")).toBeTruthy();
    const removeButtons = screen.getAllByLabelText("package_modal_aria_remove");
    await user.click(removeButtons[removeButtons.length - 1]);

    await user.click(submitButton());

    await waitFor(() => expect(mocks.create).toHaveBeenCalledTimes(1));
    const payload = mocks.create.mock.calls[0][0] as { included_services?: string[] };
    expect(payload.included_services).toEqual(["Breakfast"]);
  });
});
