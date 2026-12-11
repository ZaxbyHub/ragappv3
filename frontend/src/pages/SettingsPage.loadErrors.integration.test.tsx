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
});
