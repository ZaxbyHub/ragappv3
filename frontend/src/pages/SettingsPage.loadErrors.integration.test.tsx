import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mockSettings } from "@/fixtures/settings";
import type { SettingsResponse } from "@/lib/api";
import { useSettingsStore } from "@/stores/useSettingsStore";

const { mockGetSettings } = vi.hoisted(() => ({ mockGetSettings: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, getSettings: mockGetSettings };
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
    Tabs: ({ value, onValueChange, children }: { value: string; onValueChange: (v: string) => void; children: React.ReactNode }) =>
      ReactMod.createElement(ValueCtx.Provider, { value }, ReactMod.createElement(ChangeCtx.Provider, { value: onValueChange }, children)),
    TabsList: ({ children }: { children: React.ReactNode }) => ReactMod.createElement("div", null, children),
    TabsTrigger: ({ value, children, ...rest }: { value: string; children: React.ReactNode; [key: string]: unknown }) => {
      const onValueChange = ReactMod.useContext(ChangeCtx);
      const active = ReactMod.useContext(ValueCtx);
      return ReactMod.createElement("button", { role: "tab", "aria-selected": active === value, onClick: () => onValueChange(value), ...rest }, children);
    },
    TabsContent: ({ value, children }: { value: string; children: React.ReactNode }) => {
      const active = ReactMod.useContext(ValueCtx);
      return active === value ? ReactMod.createElement("div", null, children) : null;
    },
  };
});

import SettingsPage from "@/pages/SettingsPage";

describe("SettingsPage load clears stale errors", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    mockGetSettings.mockReset();
  });

  afterEach(() => cleanup());

  it("clears validation errors when the page load resolves", async () => {
    let resolveSettings!: (value: SettingsResponse) => void;
    mockGetSettings.mockReturnValue(new Promise<SettingsResponse>((resolve) => {
      resolveSettings = resolve;
    }));
    act(() => {
      useSettingsStore.getState().setSettings(mockSettings);
      useSettingsStore.getState().initializeForm(mockSettings);
      useSettingsStore.getState().setErrors({ chat_model: "stale validation error" });
    });

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={queryClient}><SettingsPage /></QueryClientProvider>);
    await screen.findByRole("tab", { name: /overview/i });
    await act(async () => {
      resolveSettings(mockSettings);
      await Promise.resolve();
    });

    expect(useSettingsStore.getState().errors).toEqual({});
  });

  // PC-9 discharge (plan-critic round 1, Phase 4.5): the merge must compare
  // live values against snapshots captured WHEN THE GET WAS ISSUED, not
  // against resolution-time dirtiness alone.

  it("keeps an edit that was already dirty when the GET began (pre-existing-dirty)", async () => {
    let resolveSettings!: (value: SettingsResponse) => void;
    mockGetSettings.mockReturnValue(new Promise<SettingsResponse>((resolve) => {
      resolveSettings = resolve;
    }));
    // The operator edits BEFORE this page's GET is issued (shell pre-fill
    // made the form interactive): live=X, loaded=B.
    act(() => {
      useSettingsStore.getState().setSettings(mockSettings);
      useSettingsStore.getState().initializeForm(mockSettings);
      useSettingsStore.getState().updateFormField("chat_model", "mid-flight-edit");
    });

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={queryClient}><SettingsPage /></QueryClientProvider>);
    await screen.findByRole("tab", { name: /overview/i });

    // The server would overwrite the pre-GET edit with its own value; the
    // request-time dirty flag (requestSnapshot != loadedSnapshot) must win.
    const serverValue = { ...mockSettings, chat_model: "server-side-model" };
    await act(async () => {
      resolveSettings(serverValue as SettingsResponse);
      await Promise.resolve();
    });

    const state = useSettingsStore.getState();
    expect(state.formData.chat_model).toBe("mid-flight-edit");
    expect(state.dirtyFields().has("chat_model")).toBe(true);
  });

  it("takes the server value when an in-flight edit reverts to the request-time baseline", async () => {
    let resolveSettings!: (value: SettingsResponse) => void;
    mockGetSettings.mockReturnValue(new Promise<SettingsResponse>((resolve) => {
      resolveSettings = resolve;
    }));
    const baseline = mockSettings.chat_model;
    act(() => {
      useSettingsStore.getState().setSettings(mockSettings);
      useSettingsStore.getState().initializeForm(mockSettings);
    });

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={queryClient}><SettingsPage /></QueryClientProvider>);
    await screen.findByRole("tab", { name: /overview/i });

    // During the flight the operator types then reverts to the exact
    // request-time value: live == requestSnapshot == loadedSnapshot for this
    // field, so there is no net user edit and the server value must win.
    act(() => {
      useSettingsStore.getState().updateFormField("chat_model", "typed-then-reverted");
      useSettingsStore.getState().updateFormField("chat_model", baseline);
    });

    const serverValue = { ...mockSettings, chat_model: "server-side-model" };
    await act(async () => {
      resolveSettings(serverValue as SettingsResponse);
      await Promise.resolve();
    });

    const state = useSettingsStore.getState();
    expect(state.formData.chat_model).toBe("server-side-model");
    expect(state.dirtyFields().has("chat_model")).toBe(false);
  });
});
