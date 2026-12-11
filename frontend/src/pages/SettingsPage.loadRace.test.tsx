// Acceptance check for the Settings page's load-race handling.
//
// Trace 1167-1255-settings-ui: AC5 / #1255 AC3.
//
// The shell pre-fills the settings store (K-21), so the form is interactive
// before this page's own GET /settings resolves. The load effect then calls
// `initializeForm(data)` unconditionally, replacing the form wholesale — an
// edit made while the request was in flight is silently lost.
//
// RED at base, GREEN after the fix (the load path preserves in-flight edits).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mockSettings } from "@/fixtures/settings";
import type { SettingsResponse } from "@/lib/api";
import { useSettingsStore } from "@/stores/useSettingsStore";

const { mockGetSettings, mockUpdateSettings, mockTestConnections } = vi.hoisted(
  () => ({
    mockGetSettings: vi.fn(),
    mockUpdateSettings: vi.fn(),
    mockTestConnections: vi.fn(),
  }),
);

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    getSettings: mockGetSettings,
    updateSettings: mockUpdateSettings,
    testConnections: mockTestConnections,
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

function renderSettingsPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <SettingsPage />
    </QueryClientProvider>,
  );
}

describe("SettingsPage load race (AC5)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    mockUpdateSettings.mockReset().mockResolvedValue(mockSettings);
    mockTestConnections.mockReset().mockResolvedValue({});
  });

  afterEach(() => {
    cleanup();
  });

  it("edit made before the page load resolves survives", async () => {
    // This page's own GET /settings stays in flight until we release it.
    let resolveSettings!: (value: SettingsResponse) => void;
    mockGetSettings.mockReset().mockReturnValue(
      new Promise<SettingsResponse>((resolve) => {
        resolveSettings = resolve;
      }),
    );

    // The shell pre-fills the store, so the form is live before the load.
    act(() => {
      useSettingsStore.getState().setSettings(mockSettings);
      useSettingsStore.getState().initializeForm(mockSettings);
    });

    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });

    // The operator edits a setting while the page's load is still in flight.
    act(() => {
      useSettingsStore.getState().updateFormField("retrieval_top_k", 99);
    });
    expect(useSettingsStore.getState().formData.retrieval_top_k).toBe(99);

    // Now the page's own load resolves with the server snapshot.
    await act(async () => {
      resolveSettings(mockSettings);
      await Promise.resolve();
    });

    expect(useSettingsStore.getState().formData.retrieval_top_k).toBe(99);
    expect(useSettingsStore.getState().dirtyFields().has("retrieval_top_k")).toBe(
      true,
    );
  });
});
