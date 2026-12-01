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
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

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
// One-time legacy reset marker (#1256 F-001): a preference saved by this
// build is exactly marker + key; a key without the marker is a legacy value.
const PREF_VERSION_KEY = "activity-tray-pref-version";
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
  useChatShellStore.setState({ evidenceSheetOpen: false });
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

describe("ActivityTray stays below the chat header (issue #1256)", () => {
  it("caps the anchor and the list at 4rem from the top plus the tray's own chrome", async () => {
    const user = userEvent.setup();
    setInnerWidth(390);
    renderTray();
    const region = screen.getByRole("region", { name: "Activity" });
    const tokens = (el: HTMLElement) => el.className.split(/\s+/);
    const clearance =
      "min(max(var(--composer-clearance,0px),var(--documents-clearance,0px))";
    // Collapsed pill: 4rem header allowance + 2.5rem pill. The phone (base)
    // token and the md: token are pinned separately (#1256 F-005a): a
    // substring check would also match the md: variant alone.
    expect(tokens(region)).toEqual(
      expect.arrayContaining([
        `bottom-[max(10rem,${clearance},100dvh-6.5rem))]`,
        `md:bottom-[max(13.5rem,${clearance},100dvh-6.5rem))]`,
      ]),
    );

    await user.click(trayHeader());
    // Expanded: 4rem header allowance + 5rem header/Hide rows, for the anchor
    // and for the list's remaining height (the 4rem only where a composer
    // publishes a clearance). The anchor rides the larger of the composer
    // and documents-table clearances (only one is published per route).
    expect(tokens(region)).toEqual(
      expect.arrayContaining([
        `bottom-[max(10rem,${clearance},100dvh-9rem))]`,
        `md:bottom-[max(13.5rem,${clearance},100dvh-9rem))]`,
      ]),
    );
    expect(tokens(screen.getByRole("list"))).toEqual(
      expect.arrayContaining([
        `max-h-[clamp(0px,calc(100dvh-max(10rem,${clearance},100dvh-9rem))-5rem-min(4rem,var(--composer-clearance,0px))),18rem)]`,
        `md:max-h-[clamp(0px,calc(100dvh-max(13.5rem,${clearance},100dvh-9rem))-5rem-min(4rem,var(--composer-clearance,0px))),18rem)]`,
      ]),
    );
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

  it("a header click on an already-expanded tray writes nothing (#1256 F-004)", async () => {
    const user = userEvent.setup();
    setInnerWidth(1024);
    renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");

    await user.click(trayHeader());
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();
  });
});

describe("ActivityTray one-time legacy preference reset (#1256 F-001)", () => {
  it("discards a value stored by an earlier build and applies the phone default", () => {
    setInnerWidth(390);
    // Earlier builds wrote the key on every mount and had no marker.
    window.localStorage.setItem(TRAY_KEY, "false");
    expect(window.localStorage.getItem(PREF_VERSION_KEY)).toBeNull();

    renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("listitem")).toBeNull();
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();
    // The marker is written, so the reset runs at most once per browser.
    expect(window.localStorage.getItem(PREF_VERSION_KEY)).toBe("2");
  });

  it("keeps a preference the user set by a click after the reset across remounts", async () => {
    const user = userEvent.setup();
    setInnerWidth(390);
    window.localStorage.setItem(TRAY_KEY, "true"); // legacy value
    const first = renderTray();
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();

    await user.click(trayHeader());
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("false");
    first.unmount();

    renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("false");
  });

  it("a stored value with the marker wins over the viewport default", () => {
    setInnerWidth(390);
    // A preference saved by this build: marker + key.
    window.localStorage.setItem(PREF_VERSION_KEY, "2");
    window.localStorage.setItem(TRAY_KEY, "false");
    const phone = renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("false");
    phone.unmount();

    setInnerWidth(1024);
    window.localStorage.setItem(TRAY_KEY, "true");
    renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("true");
  });
});

describe("ActivityTray behind the open evidence sheet (issue #1256)", () => {
  function trayClass(): string {
    return screen.getByRole("region", { name: "Activity" }).className;
  }

  it("keeps the user's expanded state, drops the composer clearance and writes nothing while the sheet is open", () => {
    setInnerWidth(800);
    renderTray();
    // User state: expanded (absent key at >=768), one row listed, riding the
    // composer clearance.
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(trayClass()).toContain("--composer-clearance");

    act(() => useChatShellStore.getState().setEvidenceSheetOpen(true));
    // No forced pill: the user's expanded state renders, at the plain floor
    // anchor (bottom-40 / md:bottom-54) with no clearance term.
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(trayClass()).not.toContain("--composer-clearance");
    expect(trayClass()).not.toContain("--documents-clearance");
    expect(trayClass().split(/\s+/)).toEqual(
      expect.arrayContaining(["fixed", "bottom-40", "md:bottom-54", "z-40"]),
    );
    // The list is capped under the 45vh peek top so the panel stays behind
    // the sheet.
    expect(screen.getByRole("list").className).not.toContain("--composer-clearance");
    expect(screen.getByRole("list").className).toContain("45vh");
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();

    act(() => useChatShellStore.getState().setEvidenceSheetOpen(false));
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(trayClass()).toContain("--composer-clearance");
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();
  });

  it("keeps a collapsed state collapsed and a stored preference untouched while the sheet is open", () => {
    setInnerWidth(390);
    // Phone default (no key): collapsed, and the sheet does not change it.
    const absent = renderTray();
    act(() => useChatShellStore.getState().setEvidenceSheetOpen(true));
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();
    act(() => useChatShellStore.getState().setEvidenceSheetOpen(false));
    expect(trayHeader()).toHaveAttribute("aria-expanded", "false");
    expect(window.localStorage.getItem(TRAY_KEY)).toBeNull();
    absent.unmount();

    // Stored "false" (expanded) stays expanded and stays "false".
    window.localStorage.setItem(TRAY_KEY, "false");
    renderTray();
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    act(() => useChatShellStore.getState().setEvidenceSheetOpen(true));
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("false");
    act(() => useChatShellStore.getState().setEvidenceSheetOpen(false));
    expect(trayHeader()).toHaveAttribute("aria-expanded", "true");
    expect(window.localStorage.getItem(TRAY_KEY)).toBe("false");
  });
});

describe("ActivityTray job list focus (issue #1256)", () => {
  it("restores focus to the tray header when the focused job list loses its last row", () => {
    setInnerWidth(1024);
    const view = renderTray();
    const list = screen.getByRole("list", { name: "Background jobs" });
    expect(list).toHaveAttribute("tabindex", "0");
    act(() => list.focus());
    expect(list).toHaveFocus();

    mockUseActivityJobs.mockImplementation(() => ({
      rows: [],
      loading: false,
      refresh: vi.fn(),
    }));
    view.rerender(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <ActivityTray />
      </QueryClientProvider>,
    );

    expect(trayHeader()).toHaveFocus();
  });

  it("does not move focus to the header after the list was deliberately blurred to the body (#1256 F-002)", async () => {
    setInnerWidth(1024);
    const view = renderTray();
    const list = screen.getByRole("list", { name: "Background jobs" });
    act(() => list.focus());
    expect(list).toHaveFocus();
    // A deliberate blur to <body> (click on a non-focusable page area):
    // null relatedTarget, list still connected.
    act(() => list.blur());
    expect(document.activeElement).toBe(document.body);
    // Let the macrotask disambiguation run.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    mockUseActivityJobs.mockImplementation(() => ({
      rows: [],
      loading: false,
      refresh: vi.fn(),
    }));
    view.rerender(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <ActivityTray />
      </QueryClientProvider>,
    );

    expect(trayHeader()).not.toHaveFocus();
    expect(document.activeElement).toBe(document.body);
  });
});

describe("ActivityTray behind-sheet cap matches the evidence sheet peek (#1256 F-008b)", () => {
  it("uses the same vh value as ChatShell's SheetContent peek and <main> padding", () => {
    const chatShell = readFileSync(
      path.join(
        path.dirname(fileURLToPath(import.meta.url)),
        "../../pages/ChatShell.tsx",
      ),
      "utf8",
    );
    const sheetPeek = chatShell.match(
      /sheetExpanded \? "h-\[\d+vh\]" : "h-\[(\d+)vh\]"/,
    )?.[1];
    const mainPadding = chatShell.match(
      /sheetExpanded \? "\d+vh" : "(\d+)vh"/,
    )?.[1];
    expect(sheetPeek, "ChatShell SheetContent peek height").toBeDefined();
    expect(mainPadding, "ChatShell <main> peek padding").toBe(sheetPeek);

    setInnerWidth(800);
    renderTray();
    act(() => useChatShellStore.getState().setEvidenceSheetOpen(true));
    const capValues = [
      ...screen.getByRole("list").className.matchAll(/calc\((\d+)vh-/g),
    ].map((m) => m[1]);
    // Base and md: caps.
    expect(capValues).toHaveLength(2);
    expect(capValues).toEqual([sheetPeek, sheetPeek]);
  });
});
