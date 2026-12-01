// frontend/src/components/layout/ActivityTray.mobileDefault.test.tsx
//
// Issue #1256 (U-01) Design 2: below 768px the tray starts collapsed when no
// preference is stored; a stored "true"/"false" always wins (the #1158
// persistence contract). At >=768px the absent-key default stays expanded
// (pinned by ActivityTray.audit1115.collapsed.test.tsx at jsdom's 1024).
//
// Harness mirrors ActivityTray.audit1115.collapsed.test.tsx (vi.hoisted mock
// factories, empty-stores zustand stand-in, backed localStorage sham).

import { afterAll, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const { mockUseActivityJobs } = vi.hoisted(() => ({
  mockUseActivityJobs: vi.fn(),
}));

vi.mock("@/hooks/useJobStatus", () => ({
  useActivityJobs: mockUseActivityJobs,
}));

vi.mock("@/lib/api/wiki", () => ({
  cancelWikiJob: vi.fn(),
  retryWikiJob: vi.fn(),
}));

vi.mock("@/lib/api/draftRoom", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api/draftRoom")>()),
  cancelDraftJob: vi.fn(),
  retryDraftJob: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  cancelDocumentIngest: vi.fn(),
}));

vi.mock("@/stores/useUploadStore", () => {
  const emptyUploadState = {
    uploads: [],
    isProcessing: false,
    activeVaultId: null,
    chatAttachmentIds: [],
  };
  return {
    useUploadStore: (selector?: (state: typeof emptyUploadState) => unknown) =>
      selector ? selector(emptyUploadState) : emptyUploadState,
    phaseLabelFor: (phase?: string | null) => phase ?? null,
  };
});

vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), info: vi.fn() },
}));

import { ActivityTray } from "./ActivityTray";
import { useChatShellStore } from "@/stores/useChatShellStore";

const TRAY_KEY = "activity-tray-collapsed";
const originalInnerWidth = window.innerWidth;

function setInnerWidth(width: number) {
  Object.defineProperty(window, "innerWidth", {
    writable: true,
    configurable: true,
    value: width,
  });
}

// src/test/setup.ts replaces localStorage with no-op vi.fn()s; install a
// backed store so absent vs stored keys are observable.
function installBackingLocalStorage(): void {
  const backing = new Map<string, string>();
  const sham = {
    getItem: (key: string) => backing.get(key) ?? null,
    setItem: (key: string, value: string) => void backing.set(key, value),
    removeItem: (key: string) => void backing.delete(key),
    clear: () => backing.clear(),
    key: (index: number) => [...backing.keys()][index] ?? null,
    get length() {
      return backing.size;
    },
  };
  Object.defineProperty(window, "localStorage", {
    value: sham,
    writable: true,
    configurable: true,
  });
}

function renderTray() {
  return render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <ActivityTray />
    </QueryClientProvider>,
  );
}

function trayHeader(): HTMLElement {
  return within(screen.getByRole("region", { name: "Activity" })).getByRole(
    "button",
    { name: /activity/i },
  );
}

beforeEach(() => {
  installBackingLocalStorage();
  useChatShellStore.setState({ evidenceSheetFull: false });
  mockUseActivityJobs.mockImplementation(() => ({
    rows: [
      {
        family: "wiki" as const,
        key: "wiki-31",
        title: "Wiki compile",
        phase: "running",
        status: "running",
        terminal: false,
        cancellable: false,
        retryable: false,
        jobId: 31,
        vaultId: 1,
      },
    ],
    loading: false,
    refresh: vi.fn(),
  }));
});

afterAll(() => {
  setInnerWidth(originalInnerWidth);
});

describe("ActivityTray mobile default (issue #1256)", () => {
  it("starts collapsed below 768px unless a preference is stored", () => {
    setInnerWidth(390);

    // No stored preference at 390px: collapsed (no rows, no Hide control).
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();
    const absent = renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("listitem")).toBeNull();
    absent.unmount();

    // A stored "false" wins over the phone default: expanded.
    window.localStorage.setItem(TRAY_KEY, "false");
    const storedFalse = renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    storedFalse.unmount();

    // A stored "true" stays collapsed.
    window.localStorage.setItem(TRAY_KEY, "true");
    const storedTrue = renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    storedTrue.unmount();

    // The breakpoint is 768: at exactly 768 with no preference, expanded.
    window.localStorage.removeItem(TRAY_KEY);
    setInnerWidth(768);
    renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
  });
});

describe("ActivityTray persists only explicit toggles (issue #1256 Decision B)", () => {
  it("mounting with no stored key leaves the key absent", () => {
    for (const width of [390, 1024]) {
      setInnerWidth(width);
      const view = renderTray();
      expect(trayHeader()).toHaveAttribute(
        "aria-expanded",
        width < 768 ? "false" : "true",
      );
      expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();
      view.unmount();
    }
  });

  it("clicking the header writes the new value", async () => {
    const user = userEvent.setup();
    setInnerWidth(390);
    renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();

    await user.click(trayHeader());
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("false");

    await user.click(
      within(screen.getByRole("region", { name: "Activity" })).getByRole(
        "button",
        { name: /hide/i },
      ),
    );
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("true");
  });
});

describe("ActivityTray under the full-height evidence sheet (issue #1256 Decision A)", () => {
  it("renders collapsed without writing the key and restores the user's state when the flag clears", () => {
    setInnerWidth(800);
    renderTray();
    // User state: expanded (absent key at >=768), one row listed.
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("listitem")).toHaveLength(1);

    act(() => useChatShellStore.getState().setEvidenceSheetFull(true));
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("listitem")).toBeNull();
    expect(screen.queryByRole("button", { name: /hide/i })).toBeNull();
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();

    act(() => useChatShellStore.getState().setEvidenceSheetFull(false));
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();
  });

  it("keeps a stored expanded preference untouched while forced collapsed", () => {
    setInnerWidth(390);
    window.localStorage.setItem(TRAY_KEY, "false");
    renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");

    act(() => useChatShellStore.getState().setEvidenceSheetFull(true));
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("false");

    act(() => useChatShellStore.getState().setEvidenceSheetFull(false));
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("false");
  });
});
