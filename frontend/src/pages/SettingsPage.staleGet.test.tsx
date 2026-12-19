// Feedback F-003 page leg (Stage B R1): a stale GET — one whose response
// predates a save that completed while it was in flight — must update
// NEITHER the form/baseline (store guard) nor the settings object (the
// page-level `if (applied) setSettings(data)` conditional).
//
// RED if the page guard is reverted to unconditional setSettings(data):
// the settings object would fall back to the pre-save payload (8) while the
// store correctly keeps the saved value (99).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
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
    TabsContent: ({
      value,
      children,
    }: {
      value: string;
      children: React.ReactNode;
    }) => {
      const active = ReactMod.useContext(ValueCtx);
      return active === value
        ? ReactMod.createElement("div", null, children)
        : null;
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

describe("SettingsPage stale GET after save (F-003 / Stage B R1)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    mockUpdateSettings.mockReset().mockResolvedValue(mockSettings);
    mockTestConnections.mockReset().mockResolvedValue({});
  });

  afterEach(() => cleanup());

  it("keeps settings, form and baseline at the saved value when a stale load resolves", async () => {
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

    // Edit and SAVE while the page's own GET is still in flight.
    act(() => {
      useSettingsStore.getState().updateFormField("retrieval_top_k", 99);
    });
    mockUpdateSettings.mockReset().mockResolvedValue({
      ...mockSettings,
      retrieval_top_k: 99,
    } as SettingsResponse);
    screen.getByRole("button", { name: "Save Changes" }).click();
    await waitFor(() =>
      expect(useSettingsStore.getState().settings?.retrieval_top_k).toBe(99),
    );
    expect(useSettingsStore.getState().loadedFormData.retrieval_top_k).toBe(99);

    // The stale GET resolves with the PRE-save server payload (8).
    await act(async () => {
      resolveSettings(mockSettings);
      await Promise.resolve();
    });

    // All three representations must retain the save (99), not regress to 8.
    expect(useSettingsStore.getState().settings?.retrieval_top_k).toBe(99);
    expect(useSettingsStore.getState().formData.retrieval_top_k).toBe(99);
    expect(useSettingsStore.getState().loadedFormData.retrieval_top_k).toBe(99);
    expect(
      useSettingsStore.getState().dirtyFields().has("retrieval_top_k"),
    ).toBe(false);
  });
});
