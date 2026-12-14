// Acceptance check for the Settings page's direct-link tab restoration.
//
// Trace 1167-1255-settings-ui: AC33 / check C33.
//
// #1167's `## Scope` names "direct-link tab restoration" as in-scope
// behavior that no numbered AC binds; this check gives that Scope item an
// acceptance criterion of its own.
//
// At base `SettingsPage.tsx` hardcodes `useState<SettingsTab>("overview")`:
// the `?tab=` query parameter is never read on mount, so a deep link to
// /settings?tab=models lands on Overview, and switching tabs never writes
// the active tab back into the URL.
//
// RED at base, GREEN after the fix (the active tab is seeded from the URL
// on mount, an unknown tab id falls back to overview, and a tab change
// writes the active tab back to the URL).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useEffect } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { mockSettings } from "@/fixtures/settings";
import { useSettingsStore } from "@/stores/useSettingsStore";

const { mockGetSettings, mockUpdateSettings, mockTestConnections, mockListWikiJobs } =
  vi.hoisted(() => ({
    mockGetSettings: vi.fn(),
    mockUpdateSettings: vi.fn(),
    mockTestConnections: vi.fn(),
    mockListWikiJobs: vi.fn(),
  }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    getSettings: mockGetSettings,
    updateSettings: mockUpdateSettings,
    testConnections: mockTestConnections,
    // The Maintenance tab polls the wiki job list on mount; stub it so the
    // check stays offline and hermetic.
    listWikiJobs: mockListWikiJobs,
  };
});

vi.mock("@/hooks/useHealthCheck", () => ({
  useHealthCheck: () => ({
    backend: true,
    embeddings: true,
    chat: true,
    loading: false,
    lastChecked: null,
  }),
}));

vi.mock("@/components/ui/tabs", async () => {
  const ReactMod = await import("react");
  const ValueCtx = ReactMod.createContext<string>("");
  const ChangeCtx = ReactMod.createContext<(v: string) => void>(() => {});
  return {
    Tabs: ({
      value,
      onValueChange,
      children,
    }: {
      value: string;
      onValueChange: (v: string) => void;
      children: React.ReactNode;
    }) =>
      ReactMod.createElement(
        ValueCtx.Provider,
        { value },
        ReactMod.createElement(
          ChangeCtx.Provider,
          { value: onValueChange },
          children,
        ),
      ),
    TabsList: ({ children }: { children: React.ReactNode }) =>
      ReactMod.createElement("div", null, children),
    TabsTrigger: ({
      value,
      children,
      ...rest
    }: {
      value: string;
      children: React.ReactNode;
      [key: string]: unknown;
    }) => {
      const onValueChange = ReactMod.useContext(ChangeCtx);
      const active = ReactMod.useContext(ValueCtx);
      return ReactMod.createElement(
        "button",
        {
          role: "tab",
          "aria-selected": active === value,
          onClick: () => onValueChange(value),
          ...rest,
        },
        children,
      );
    },
    TabsContent: ({ value, children }: { value: string; children: React.ReactNode }) => {
      const active = ReactMod.useContext(ValueCtx);
      return active === value ? ReactMod.createElement("div", null, children) : null;
    },
  };
});

import SettingsPage from "@/pages/SettingsPage";

/** The six settings tabs, in the order the page renders their triggers. */
const TABS = [
  { id: "overview", label: "Overview" },
  { id: "models", label: "Models" },
  { id: "documents", label: "Documents" },
  { id: "retrieval", label: "Retrieval" },
  { id: "wiki", label: "Wiki & Curator" },
  { id: "maintenance", label: "Maintenance" },
] as const;

/**
 * The router's current query string. A fix that drives the tab through the
 * router (`useSearchParams` / `setSearchParams`) updates this instead of
 * `window.location`, and the check accepts either surface.
 */
const routerState = { search: "" };

/** Every URL handed to `history.replaceState` since the last reset. */
const historyUrls: string[] = [];

function LocationProbe() {
  const location = useLocation();
  useEffect(() => {
    routerState.search = location.search;
  }, [location.search]);
  return null;
}

/** The tab trigger whose visible label starts with `label`. */
function tabTrigger(label: string): HTMLElement {
  const trigger = screen
    .getAllByRole("tab")
    .find((node) => (node.textContent ?? "").trim().startsWith(label));
  if (!trigger) throw new Error(`No tab trigger labelled "${label}"`);
  return trigger;
}

/** Point both the browser URL and the router at `/settings<query>`. */
function setUrl(query: string) {
  window.history.replaceState({}, "", `/settings${query}`);
  routerState.search = query;
}

/**
 * Render the settings page with `query` as the tab query string.
 *
 * `window.history.replaceState` and a `MemoryRouter` are both primed with the
 * same URL so the check does not presuppose which surface the fix writes to.
 */
function renderSettingsPage(query: string) {
  setUrl(query);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <MemoryRouter initialEntries={[`/settings${query}`]}>
      <QueryClientProvider client={queryClient}>
        <LocationProbe />
        <SettingsPage />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

/** Does the URL (browser, router or history call) name `tabId` as the tab? */
function urlNamesTab(tabId: string): boolean {
  return (
    window.location.search.includes(`tab=${tabId}`) ||
    routerState.search.includes(`tab=${tabId}`) ||
    historyUrls.some((url) => url.includes(`tab=${tabId}`))
  );
}

describe("SettingsPage direct-link tab restoration (AC33)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
    mockUpdateSettings.mockReset().mockResolvedValue(mockSettings);
    mockTestConnections.mockReset().mockResolvedValue({});
    mockListWikiJobs.mockReset().mockResolvedValue([]);
    historyUrls.length = 0;
    // Spy (call-through) so a tab change that writes the URL is observable
    // even when the browser URL is not the surface the fix writes to.
    const originalReplaceState = window.history.replaceState.bind(window.history);
    vi.spyOn(window.history, "replaceState").mockImplementation(
      (data: unknown, unused: string, url?: string | URL | null) => {
        historyUrls.push(String(url ?? ""));
        originalReplaceState(data, unused, url);
      },
    );
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    window.history.replaceState({}, "", "/settings");
  });

  it("seeds the active tab from the URL and keeps it in sync", async () => {
    // (1) A deep link selects the tab named in the query string.
    renderSettingsPage("?tab=models");
    await screen.findByRole("tab", { name: /overview/i });
    expect(tabTrigger("Models")).toHaveAttribute("aria-selected", "true");
    expect(tabTrigger("Overview")).toHaveAttribute("aria-selected", "false");

    // (2) Every valid tab id seeds its own tab — and only that tab.
    for (const tab of TABS) {
      cleanup();
      renderSettingsPage(`?tab=${tab.id}`);
      await screen.findByRole("tab", { name: /overview/i });
      expect(
        tabTrigger(tab.label),
        `?tab=${tab.id} must activate the "${tab.label}" tab`,
      ).toHaveAttribute("aria-selected", "true");
      for (const other of TABS) {
        if (other.id === tab.id) continue;
        expect(
          tabTrigger(other.label),
          `?tab=${tab.id} must not activate the "${other.label}" tab`,
        ).toHaveAttribute("aria-selected", "false");
      }
    }

    // (3) An unknown tab id falls back to overview.
    cleanup();
    renderSettingsPage("?tab=not-a-real-tab");
    await screen.findByRole("tab", { name: /overview/i });
    expect(tabTrigger("Overview")).toHaveAttribute("aria-selected", "true");

    // (4) An absent tab id falls back to overview.
    cleanup();
    renderSettingsPage("");
    await screen.findByRole("tab", { name: /overview/i });
    expect(tabTrigger("Overview")).toHaveAttribute("aria-selected", "true");

    // (5) Switching tabs writes the active tab back to the URL.
    cleanup();
    renderSettingsPage("?tab=models");
    await screen.findByRole("tab", { name: /overview/i });
    historyUrls.length = 0;

    fireEvent.click(tabTrigger("Retrieval"));

    expect(tabTrigger("Retrieval")).toHaveAttribute("aria-selected", "true");
    expect(
      urlNamesTab("retrieval"),
      `the URL must reflect the active tab (browser: "${window.location.search}", router: "${routerState.search}", history: ${JSON.stringify(historyUrls)})`,
    ).toBe(true);
  });

  it("opens Maintenance for a stuckRecord deep link even when ?tab names another tab", async () => {
    // Merge-resolution contract: `stuckRecord` wins over `tab` on mount.
    renderSettingsPage("?tab=models&stuckRecord=draft-job:21");
    await screen.findByRole("tab", { name: /overview/i });
    await waitFor(() =>
      expect(tabTrigger("Maintenance")).toHaveAttribute("aria-selected", "true"),
    );
    expect(tabTrigger("Models")).toHaveAttribute("aria-selected", "false");
  });

  it("drops stuckRecord from the URL when the user leaves Maintenance", async () => {
    renderSettingsPage("?tab=maintenance&stuckRecord=draft-job:21");
    await screen.findByRole("tab", { name: /overview/i });
    expect(tabTrigger("Maintenance")).toHaveAttribute("aria-selected", "true");

    fireEvent.click(tabTrigger("Models"));

    await waitFor(() => expect(routerState.search).toContain("tab=models"));
    expect(routerState.search).not.toContain("stuckRecord");
    // The deep link must not yank the user back to Maintenance afterwards.
    await act(async () => {
      await Promise.resolve();
    });
    expect(tabTrigger("Models")).toHaveAttribute("aria-selected", "true");
    expect(tabTrigger("Maintenance")).toHaveAttribute("aria-selected", "false");
  });

  describe("without a router", () => {
    function renderWithoutRouter() {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={queryClient}>
          <SettingsPage />
        </QueryClientProvider>,
      );
    }

    it("seeds the tab from window.location and mirrors changes via replaceState", async () => {
      window.history.replaceState({}, "", "/settings?tab=models");
      renderWithoutRouter();
      await screen.findByRole("tab", { name: /overview/i });
      expect(tabTrigger("Models")).toHaveAttribute("aria-selected", "true");
      expect(tabTrigger("Overview")).toHaveAttribute("aria-selected", "false");

      fireEvent.click(tabTrigger("Retrieval"));

      expect(tabTrigger("Retrieval")).toHaveAttribute("aria-selected", "true");
      expect(window.location.search).toContain("tab=retrieval");
      expect(window.location.search).not.toContain("tab=models");
    });

    it("falls back to Overview for an unknown tab id", async () => {
      window.history.replaceState({}, "", "/settings?tab=bogus");
      renderWithoutRouter();
      await screen.findByRole("tab", { name: /overview/i });
      expect(tabTrigger("Overview")).toHaveAttribute("aria-selected", "true");
    });
  });
});
