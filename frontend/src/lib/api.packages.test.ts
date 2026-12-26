import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";

function jsonResponse(payload: unknown, init?: { ok?: boolean; status?: number }) {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: init?.ok === false ? "Bad Request" : "OK",
    headers: { get: (key: string) => (key.toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => payload,
    text: async () => JSON.stringify(payload),
  } as unknown as Response;
}

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("api.packages moderation methods", () => {
  it("submits a package for review with POST /packages/{id}/submit", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: 5, title: "Draft Trip", status: "pending" }));

    const result = await api.packages.submitForReview(5);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/5/submit");
    expect(options.method).toBe("POST");
    expect(result.status).toBe("pending");
  });

  it("lists the pending queue with GET /packages/pending", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse([{ id: 1, title: "Queue Item", status: "pending" }]));

    const rows = await api.packages.listPending(0, 200);

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/pending?skip=0&limit=200");
    expect(options.method).toBeUndefined();
    expect(rows).toHaveLength(1);
    expect(rows[0].title).toBe("Queue Item");
  });

  it("approves a package with POST /packages/{id}/approve", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: 9, title: "Approved", status: "active" }));

    const result = await api.packages.approve(9);

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/9/approve");
    expect(options.method).toBe("POST");
    expect(result.status).toBe("active");
  });

  it("rejects a package with POST /packages/{id}/reject sending the reason body", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: 9, title: "Rejected", status: "rejected" }));

    await api.packages.reject(9, "Photos are missing");

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/9/reject");
    expect(options.method).toBe("POST");
    expect(JSON.parse(String(options.body))).toEqual({ reason: "Photos are missing" });
    expect((options.headers as Record<string, string>)["Content-Type"]).toBe("application/json");
  });

  it("sends status and reason for agency status changes", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: 3, status: "archived" }));

    await api.packages.setStatus(3, { status: "archived", reason: "archive" });

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/3/status");
    expect(options.method).toBe("PATCH");
    expect(JSON.parse(String(options.body))).toEqual({ status: "archived", reason: "archive" });
  });

  it("surfaces the backend rejection reason when the request fails", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ detail: "Rejection reason is required" }, { ok: false, status: 400 }),
    );

    await expect(api.packages.reject(9, "")).rejects.toThrow("Rejection reason is required");
  });
});

describe("api.packages availability methods", () => {
  it("lists availability with a date range query string", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse([
        {
          id: 1,
          package_id: 3,
          date: "2026-01-01",
          is_blocked: false,
          capacity_override: null,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ]),
    );

    const rows = await api.packages.getAvailability(3, "2026-01-01", "2026-01-31");

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/3/availability?start=2026-01-01&end=2026-01-31");
    expect(options.method).toBeUndefined();
    expect(rows).toHaveLength(1);
  });

  it("lists all availability without a range", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse([]));

    await api.packages.getAvailability(3);

    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/3/availability");
  });

  it("upserts a date with PUT carrying the flag and capacity override", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        id: 1,
        package_id: 3,
        date: "2026-01-01",
        is_blocked: true,
        capacity_override: 5,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      }),
    );

    await api.packages.upsertAvailability(3, "2026-01-01", true, 5);

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/3/availability");
    expect(options.method).toBe("PUT");
    expect(JSON.parse(String(options.body))).toEqual({
      date: "2026-01-01",
      is_blocked: true,
      capacity_override: 5,
    });
  });

  it("sends null flags when the caller omits them", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: 1 }));

    await api.packages.upsertAvailability(3, "2026-01-01");

    const [, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(String(options.body))).toEqual({
      date: "2026-01-01",
      is_blocked: null,
      capacity_override: null,
    });
  });

  it("deletes a single date entry with DELETE", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ message: "Deleted" }));

    await api.packages.deleteAvailability(3, "2026-01-01");

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/3/availability/2026-01-01");
    expect(options.method).toBe("DELETE");
  });
});

describe("api.packages moderation detail", () => {
  it("fetches the rejection record with GET /packages/{id}/moderation", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        package_id: 3,
        status: "rejected",
        rejection_reason: "No photos",
        rejected_at: "2026-01-02T00:00:00Z",
      }),
    );

    const info = await api.packages.getModeration(3);

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/packages/3/moderation");
    expect(options.method).toBeUndefined();
    expect(info.rejection_reason).toBe("No photos");
  });
});
