/**
 * SettingsPage save flow for the chat-model topology (llm_topology).
 *
 * Renders the real SettingsPage + Models tab, flips the "Chat setup"
 * selector to the unified hybrid model, and asserts that the dirty-payload
 * PUT carries llm_topology — and that a unified setup with default mode
 * Instant saves without an Instant model (the Thinking pair serves it).
 * Mock scaffolding mirrors SettingsPage.capabilitiesInvalidation.test.tsx.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { SettingsResponse, UpdateSettingsRequest } from "@/lib/api";
import { mockSettings } from "@/fixtures/settings";
import { useSettingsStore } from "@/stores/useSettingsStore";

const { mockGetSettings, mockUpdateSettings, mockTestConnections } = vi.hoisted(() => ({
  mockGetSettings: vi.fn(),
  mockUpdateSettings: vi.fn(),
  mockTestConnections: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    getSettings: mockGetSettings,
    updateSettings: mockUpdateSettings,
    testConnections: mockTestConnections,
  };
});

// SettingsPage mounts useHealthCheck, which hits the real apiClient/GET
// /health. Stub the hook (same pattern as App.draft-room.test.tsx) so this
// file only exercises the settings save flow, not network health polling.
vi.mock("@/hooks/useHealthCheck", () => ({
  useHealthCheck: () => ({
    backend: true,
    embeddings: true,
    chat: true,
    loading: false,
    lastChecked: null,
  }),
}));

// Radix Tabs cannot be activated via fireEvent.click in jsdom (pointer-capture
// / activation semantics never fire). Mock the primitive to a plain
// controlled button/div pair — identical approach to WikiPage.test.tsx line
// ~49, the established pattern in this repo (see
// .claude/skills/ci-compatibility-audit/references/frontend-testing-gotchas.md).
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
        ReactMod.createElement(ChangeCtx.Provider, { value: onValueChange }, children),
      ),
    TabsList: ({ children }: { children: React.ReactNode }) =>
      ReactMod.createElement("div", null, children),
    TabsTrigger: ({ value, children }: { value: string; children: React.ReactNode }) => {
      const onValueChange = ReactMod.useContext(ChangeCtx);
      return ReactMod.createElement(
        "button",
        { role: "tab", onClick: () => onValueChange(value) },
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
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <SettingsPage />
    </QueryClientProvider>,
  );
}

describe("SettingsPage save -> llm_topology payload", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    mockTestConnections.mockReset().mockResolvedValue({});
    mockUpdateSettings.mockReset().mockImplementation(
      async (payload: UpdateSettingsRequest): Promise<SettingsResponse> => ({
        ...mockSettings,
        ...payload,
      }),
    );
  });

  it("sends llm_topology=unified when the hybrid chat setup is chosen", async () => {
    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
    renderSettingsPage();

    fireEvent.click(await screen.findByRole("tab", { name: /models/i }));
    expect(await screen.findByLabelText("Instant chat service URL")).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("radio", { name: "One hybrid model for both modes" }),
    );
    expect(screen.queryByLabelText("Instant chat service URL")).not.toBeInTheDocument();

    const saveButton = await screen.findByRole("button", { name: "Save Changes" });
    expect(saveButton).toBeEnabled();
    fireEvent.click(saveButton);

    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));
    expect(mockUpdateSettings).toHaveBeenCalledWith({ llm_topology: "unified" });
    await waitFor(() =>
      expect(useSettingsStore.getState().dirtyFields().size).toBe(0),
    );
    expect(useSettingsStore.getState().formData.llm_topology).toBe("unified");
  });

  it("does not send hidden Instant edits left over from split", async () => {
    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
    renderSettingsPage();

    fireEvent.click(await screen.findByRole("tab", { name: /models/i }));
    fireEvent.change(await screen.findByLabelText("Instant chat service URL"), {
      target: { value: "instant.local" },
    });
    fireEvent.click(
      screen.getByRole("radio", { name: "One hybrid model for both modes" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));
    expect(mockUpdateSettings).toHaveBeenCalledWith({ llm_topology: "unified" });
    await waitFor(() =>
      expect(useSettingsStore.getState().dirtyFields().size).toBe(0),
    );
  });

  it("saves default mode Instant in unified topology without an Instant model", async () => {
    mockGetSettings.mockReset().mockResolvedValue({
      ...mockSettings,
      instant_chat_url: "",
      instant_chat_model: "",
    });
    renderSettingsPage();

    fireEvent.click(await screen.findByRole("tab", { name: /models/i }));
    fireEvent.click(
      await screen.findByRole("radio", { name: "One hybrid model for both modes" }),
    );
    fireEvent.click(screen.getByRole("radio", { name: "Instant" }));

    fireEvent.click(await screen.findByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));
    expect(mockUpdateSettings).toHaveBeenCalledWith({
      llm_topology: "unified",
      default_chat_mode: "instant",
    });
    expect(useSettingsStore.getState().errors.instant_chat_model).toBeUndefined();
  });
});
