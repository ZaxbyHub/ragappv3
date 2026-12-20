// Acceptance check for a failed API-key clear on the Settings page.
//
// Trace 1167-1255-settings-ui: AC8 / #1255 AC6.
//
// `SettingsPage.handleClearKey` catches the rejection, records the error and
// resolves WITHOUT rethrowing. The Models tab's `await onClearKey(field)`
// therefore succeeds and it clears the field locally
// (`onChange(field, "")`) — the UI reports success for an operation the
// server refused.
//
// RED at base, GREEN after the fix (the page rethrows so the Models tab's
// failure arm runs: the clear-key error is shown and the field is NOT
// cleared).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mockSettings } from "@/fixtures/settings";
import {
  useSettingsStore,
  type SettingsState,
} from "@/stores/useSettingsStore";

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

describe("SettingsPage failed clear-key (AC8)", () => {
  const writes: Array<[string, unknown]> = [];
  let originalUpdateFormField: SettingsState["updateFormField"];

  beforeEach(() => {
    useSettingsStore.getState().resetState();
    writes.length = 0;
    // Record every field write the page makes, so a local clear of the key
    // is observable even though the key's value is "" either way.
    originalUpdateFormField = useSettingsStore.getState().updateFormField;
    useSettingsStore.setState({
      updateFormField: ((
        field: Parameters<SettingsState["updateFormField"]>[0],
        value: unknown,
      ) => {
        writes.push([field as string, value]);
        (
          originalUpdateFormField as (
            f: Parameters<SettingsState["updateFormField"]>[0],
            v: unknown,
          ) => void
        )(field, value);
      }) as SettingsState["updateFormField"],
    });

    mockGetSettings
      .mockReset()
      .mockResolvedValue({ ...mockSettings, chat_api_key_set: true });
    mockUpdateSettings.mockReset().mockRejectedValue(new Error("clear refused"));
    mockTestConnections.mockReset().mockResolvedValue({});
  });

  afterEach(() => {
    cleanup();
    useSettingsStore.setState({ updateFormField: originalUpdateFormField });
  });

  it("failed clear surfaces the models tab error", async () => {
    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });

    fireEvent.click(screen.getByRole("tab", { name: /models/i }));
    const clearButton = await screen.findByRole("button", {
      name: "Clear thinking API key",
    });

    fireEvent.click(clearButton);

    // The Models tab must show the clear-key failure.
    await waitFor(() => {
      expect(
        screen.getByText("Could not clear the API key. Retry to continue."),
      ).toBeInTheDocument();
    });

    // ...and the field must NOT have been cleared locally.
    expect(
      writes.filter(([field, value]) => field === "chat_api_key" && value === ""),
    ).toHaveLength(0);
  });

  it("a successful clear preserves unsaved edits on other fields (F-001)", async () => {
    mockUpdateSettings.mockReset().mockResolvedValue({
      ...mockSettings,
      chat_api_key: "",
      chat_api_key_set: false,
    });
    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });

    // An unsaved edit on another field, made before the clear.
    act(() => {
      useSettingsStore.getState().updateFormField("retrieval_top_k", 99);
    });

    fireEvent.click(screen.getByRole("tab", { name: /models/i }));
    const clearButton = await screen.findByRole("button", {
      name: "Clear thinking API key",
    });
    fireEvent.click(clearButton);

    // The clear PUTs ONLY the key — exact body, not a subset match, so a
    // regression that merges the dirty form into the clear request fails
    // here (feedback F-001 + r2 TINF-002).
    await waitFor(() => {
      expect(mockUpdateSettings).toHaveBeenCalledWith({ chat_api_key: "" });
    });
    await waitFor(() => {
      expect(useSettingsStore.getState().formData.retrieval_top_k).toBe(99);
    });
    expect(
      useSettingsStore.getState().dirtyFields().has("retrieval_top_k"),
    ).toBe(true);
    expect(useSettingsStore.getState().formData.chat_api_key).toBe("");
  });
});
