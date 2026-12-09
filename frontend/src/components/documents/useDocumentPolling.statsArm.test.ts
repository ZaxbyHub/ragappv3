// PR #1300 review F-011 (L1-04) — the stats-armed document poll.
//
// Review F5 lets the server's in-flight stats arm the poll so a status
// filter that hides every processing row still picks up a finished ingest.
// But when a stats read FAILS, the kept stats snapshot still counts the old
// in-flight documents: before the fix the poll ran forever and every tick
// re-fired the stats-failure toast. Only a successful, current stats read
// may arm the poll.
//
// Not pinned here (accepted behaviour): a VISIBLE pending/processing row that
// is stuck server-side keeps a backed-off poll (x1.5 per tick, 30s cap).
//
// Harness copied from useDocumentPolling.k766.test.ts (the vi.importActual-
// spread "@/lib/api" mock, the sonner mock, the useAuthStore owner setup).

import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Document, DocumentStatsResponse } from "@/lib/api";
import { useAuthStore } from "@/stores/useAuthStore";

const fixture = vi.hoisted(() => ({
  listDocuments: vi.fn(),
  getDocumentStats: vi.fn(),
  getDocumentWikiStatus: vi.fn(),
  compileDocumentWiki: vi.fn(),
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    listDocuments: fixture.listDocuments,
    getDocumentStats: fixture.getDocumentStats,
    getDocumentWikiStatus: fixture.getDocumentWikiStatus,
    compileDocumentWiki: fixture.compileDocumentWiki,
  };
});

vi.mock("sonner", () => ({
  toast: { error: fixture.toastError, success: fixture.toastSuccess },
}));

import { useDocumentPolling } from "@/components/documents/useDocumentPolling";

type PollingOptions = Parameters<typeof useDocumentPolling>[0];

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) {
    await Promise.resolve();
  }
}

let publicAuthSnapshot: ReturnType<typeof useAuthStore.getState>;

function indexedRow(id: string): Document {
  return {
    id,
    filename: `${id}.txt`,
    content_type: "text/plain",
    size: 12,
    created_at: "2026-10-01T00:00:00Z",
    metadata: { status: "indexed" },
    vault_id: 1,
  } as unknown as Document;
}

function statsWithInFlight(processing: number): DocumentStatsResponse {
  return {
    total_documents: 1 + processing,
    total_chunks: 0,
    total_size_bytes: 0,
    documents_by_status: { indexed: 1, processing },
  };
}

function options(): PollingOptions {
  return {
    activeVaultId: 1,
    search: "",
    sortBy: "created_at",
    sortOrder: "desc",
    tagFilterId: null,
    folderFilterId: null,
    // A status filter hides the in-flight row: only the stats can arm.
    statusFilter: "indexed",
    uploads: [],
  };
}

/** Advance in 1s steps, each its own act(), so React commits and the poll
 * effect re-arms between steps exactly as it would in production. */
async function advance(ms: number): Promise<void> {
  for (let elapsed = 0; elapsed < ms; elapsed += 1_000) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(Math.min(1_000, ms - elapsed));
    });
  }
}

describe("useDocumentPolling stats-armed poll (review F-011)", () => {
  beforeEach(() => {
    publicAuthSnapshot = useAuthStore.getState();
    act(() => {
      useAuthStore.setState({
        user: {
          id: 101,
          username: "f011-owner",
          full_name: "F011 Owner",
          role: "member",
          is_active: true,
        },
        accessToken: "f011-token",
        isAuthenticated: true,
        isLoading: false,
        isInitialized: true,
      });
    });
    fixture.listDocuments.mockReset();
    fixture.getDocumentStats.mockReset();
    fixture.getDocumentWikiStatus.mockReset();
    fixture.compileDocumentWiki.mockReset();
    fixture.toastError.mockReset();
    fixture.toastSuccess.mockReset();
    fixture.getDocumentWikiStatus.mockImplementation((fileId: number) =>
      Promise.resolve({
        file_id: fileId,
        wiki_status: "compiled",
        pages_count: 0,
        claims_count: 0,
        active_claims: 0,
        lint_count: 0,
        pages: [],
        latest_job: null,
        job_count: 1,
      }),
    );
    fixture.listDocuments.mockImplementation(() =>
      Promise.resolve({ documents: [indexedRow("1")], total: 1 }),
    );
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    vi.useFakeTimers({
      toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"],
    });
  });

  afterEach(async () => {
    cleanup();
    await act(async () => {
      await flush();
    });
    if (vi.isFakeTimers()) vi.clearAllTimers();
    vi.useRealTimers();
    vi.restoreAllMocks();
    act(() => useAuthStore.setState(publicAuthSnapshot, true));
  });

  it("polls while the stats report in-flight work and stops once they report 0", { timeout: 30_000 }, async () => {
    let inFlight = 1;
    fixture.getDocumentStats.mockImplementation(() =>
      Promise.resolve(statsWithInFlight(inFlight)),
    );
    renderHook(() => useDocumentPolling(options()));
    await act(async () => {
      await flush();
    });

    // Sentinel: the stats-only in-flight count arms the poll (review F5).
    fixture.listDocuments.mockClear();
    await advance(2_000);
    expect(fixture.listDocuments).toHaveBeenCalledTimes(1);

    // The server now reports nothing in flight: the next stats read disarms.
    inFlight = 0;
    await advance(3_000);
    const callsAfterDrain = fixture.listDocuments.mock.calls.length;
    await advance(60_000);
    expect(fixture.listDocuments).toHaveBeenCalledTimes(callsAfterDrain);
  });

  it("a failed stats read stops the stats-armed poll and toasts once", { timeout: 30_000 }, async () => {
    let statsFail = false;
    fixture.getDocumentStats.mockImplementation(() =>
      statsFail
        ? Promise.reject(new Error("stats unavailable"))
        : Promise.resolve(statsWithInFlight(1)),
    );
    renderHook(() => useDocumentPolling(options()));
    await act(async () => {
      await flush();
    });

    // Sentinel: the stats arm the poll; the first tick fires.
    statsFail = true;
    fixture.listDocuments.mockClear();
    fixture.getDocumentStats.mockClear();
    await advance(2_000);
    expect(fixture.listDocuments).toHaveBeenCalledTimes(1);
    expect(fixture.getDocumentStats).toHaveBeenCalledTimes(1);

    // The stale snapshot (1 in flight) must not keep polling: no further
    // ticks, and the stats-failure toast fired exactly once (before the fix:
    // a tick — and a toast — every backed-off interval, forever).
    await advance(120_000);
    expect(fixture.listDocuments).toHaveBeenCalledTimes(1);
    expect(fixture.getDocumentStats).toHaveBeenCalledTimes(1);
    expect(fixture.toastError).toHaveBeenCalledTimes(1);
    expect(fixture.toastError).toHaveBeenCalledWith(
      "stats unavailable",
      expect.objectContaining({ id: "documents-stats-failure" }),
    );
  });
});
