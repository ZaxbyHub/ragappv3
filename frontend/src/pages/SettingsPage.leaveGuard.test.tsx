// Acceptance check for the Settings page's unsaved-changes leave guard.
//
// Trace 1167-1255-settings-ui: AC2 / #1167 AC2.
//
// The page registers NO navigation guard: `SettingsPage.tsx` never calls
// `useNavigationGuardStore.setConfirmLeave` (the repo's guard registry, used
// by CanvasPage and DraftRoomDetailPage and consulted by App.tsx), so
// unsaved settings edits are lost silently on in-app navigation.
//
// RED at base, GREEN after the fix.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  render,
  screen,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mockSettings } from "@/fixtures/settings";
import { useSettingsStore } from "@/stores/useSettingsStore";
import { useNavigationGuardStore } from "@/stores/useNavigationGuardStore";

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

// Radix Tabs cannot be activated via fireEvent.click in jsdom; replace them
// with plain controlled primitives (the SettingsPage.issue494 harness).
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

describe("SettingsPage leave guard (AC2)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    useNavigationGuardStore.getState().setConfirmLeave(null);
    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
    mockUpdateSettings.mockReset().mockResolvedValue(mockSettings);
    mockTestConnections.mockReset().mockResolvedValue({});
    // The operator DECLINES the leave confirmation, so a guard that asks
    // must report "do not proceed".
    window.confirm = vi.fn(() => false);
  });

  afterEach(() => {
    cleanup();
    useNavigationGuardStore.getState().setConfirmLeave(null);
  });

  it("warns before leaving with unsaved changes", async () => {
    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });

    // Nothing edited yet: leaving must not be blocked.
    const cleanGuard = useNavigationGuardStore.getState().confirmLeave;
    expect(cleanGuard === null || cleanGuard() === true).toBe(true);

    // The operator edits a setting.
    act(() => {
      useSettingsStore.getState().updateFormField("retrieval_top_k", 99);
    });

    // The page must have registered the repo's navigation guard.
    const guard = useNavigationGuardStore.getState().confirmLeave;
    expect(typeof guard).toBe("function");

    // Leaving with unsaved changes must not proceed silently: the guard
    // either asks the operator (window.confirm, declined here) or refuses.
    expect(guard?.()).toBe(false);
  });
});
