// Acceptance check for the Settings page's one global save across sections.
//
// Trace 1167-1255-settings-ui: AC34 / check C34.
//
// #1167's `## Scope` names "per-section save" as in-scope behavior that no
// numbered AC binds. This check pins the CURRENT reading of that Scope
// item as a verification: the page has ONE sticky Save button (not a
// per-tab Save redesign), and that single save must carry the edits the
// user made on EVERY tab — including tabs that are not active when Save is
// pressed.
//
// At base `pickDirtyPayload` (SettingsPage.tsx) walks every key of
// `formData` against the loaded snapshot, so the payload already spans
// tabs. This is a PRESERVING pin: it must stay green, and it turns RED if
// the save payload is ever scoped to the active tab.
//
// GREEN at base and after the fix.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { mockSettings } from "@/fixtures/settings";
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
    <MemoryRouter initialEntries={["/settings"]}>
      <QueryClientProvider client={queryClient}>
        <SettingsPage />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("SettingsPage one save across every section (AC34)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
    mockUpdateSettings.mockReset().mockResolvedValue(mockSettings);
    mockTestConnections.mockReset().mockResolvedValue({});
  });

  afterEach(() => {
    cleanup();
  });

  it("persists edits from every section through one save", async () => {
    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });

    // Three edits, each on a different tab:
    //   retrieval_top_k          — rendered by the Documents tab
    //   chat_model               — rendered by the Models tab
    //   wiki_llm_curator_enabled — rendered by the Wiki & Curator tab
    // (the curator URL/model travel with the toggle because the store
    // requires them once the curator is enabled).
    act(() => {
      const { updateFormField } = useSettingsStore.getState();
      updateFormField("retrieval_top_k", 9);
      updateFormField("chat_model", "llama3:8b");
      updateFormField("wiki_llm_curator_enabled", true);
      updateFormField("wiki_llm_curator_url", "http://localhost:11434");
      updateFormField("wiki_llm_curator_model", "curator-model");
    });

    const saveButton = screen.getByRole("button", { name: "Save Changes" });
    expect(saveButton).toBeEnabled();

    fireEvent.click(saveButton);

    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));

    // ONE payload carries every section's edits — the save is not scoped to
    // the tab that happens to be active.
    const payload = mockUpdateSettings.mock.calls[0][0] as Record<string, unknown>;
    expect(payload).toMatchObject({
      retrieval_top_k: 9,
      chat_model: "llama3:8b",
      wiki_llm_curator_enabled: true,
    });
  });
});
