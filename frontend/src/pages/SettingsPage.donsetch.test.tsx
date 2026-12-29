import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mockSettings } from "@/fixtures/settings";
import { useSettingsStore } from "@/stores/useSettingsStore";

const {
  mockGetSettings,
  mockUpdateSettings,
  mockTestConnections,
  mockTestDonsetchConnection,
  mockProbeDonsetchPublicAccess,
} = vi.hoisted(() => ({
  mockGetSettings: vi.fn(),
  mockUpdateSettings: vi.fn(),
  mockTestConnections: vi.fn(),
  mockTestDonsetchConnection: vi.fn(),
  mockProbeDonsetchPublicAccess: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    getSettings: mockGetSettings,
    updateSettings: mockUpdateSettings,
    testConnections: mockTestConnections,
    testDonsetchConnection: mockTestDonsetchConnection,
    probeDonsetchPublicAccess: mockProbeDonsetchPublicAccess,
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
  const ChangeCtx = ReactMod.createContext<(value: string) => void>(() => {});
  return {
    Tabs: ({
      value,
      onValueChange,
      children,
    }: {
      value: string;
      onValueChange: (value: string) => void;
      children: React.ReactNode;
    }) =>
      ReactMod.createElement(
        ValueCtx.Provider,
        { value },
        ReactMod.createElement(ChangeCtx.Provider, { value: onValueChange }, children),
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

const SAVED_ENDPOINT = "https://research.example.test/mcp";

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

function embeddedSettings(overrides: Record<string, unknown> = {}) {
  return {
    ...mockSettings,
    general_chat_embedded: true,
    general_chat_enabled: true,
    donsetch_url: SAVED_ENDPOINT,
    donsetch_api_key_set: false,
    ...overrides,
  };
}

async function openMaintenanceTab() {
  await screen.findByRole("tab", { name: /overview/i });
  fireEvent.click(screen.getByRole("tab", { name: /maintenance/i }));
  return screen.findByLabelText("Donsetch MCP endpoint");
}

describe("SettingsPage Donsetch settings", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    mockGetSettings.mockReset().mockResolvedValue(embeddedSettings());
    mockUpdateSettings.mockReset().mockResolvedValue(embeddedSettings());
    mockTestConnections.mockReset().mockResolvedValue({});
    mockTestDonsetchConnection.mockReset().mockResolvedValue({ ok: true });
    mockProbeDonsetchPublicAccess.mockReset().mockResolvedValue({ ok: true });
  });

  afterEach(() => {
    cleanup();
  });

  it("keeps the Bearer key out of the settings store and tests only after saving", async () => {
    mockGetSettings.mockResolvedValue(
      embeddedSettings({ donsetch_url: "", donsetch_api_key_set: false }),
    );
    mockUpdateSettings.mockResolvedValue(
      embeddedSettings({ donsetch_api_key_set: true }),
    );
    renderSettingsPage();
    await openMaintenanceTab();

    const endpoint = screen.getByLabelText("Donsetch MCP endpoint");
    const key = screen.getByLabelText("Bearer API key (optional)");
    expect(key).toHaveAttribute("type", "password");
    fireEvent.change(endpoint, { target: { value: SAVED_ENDPOINT } });
    fireEvent.change(key, { target: { value: "donsetch-secret" } });

    expect(useSettingsStore.getState().formData).not.toHaveProperty("donsetch_api_key");
    expect(screen.getByRole("button", { name: "Check saved connection" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Check public search and page read" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => {
      expect(mockUpdateSettings).toHaveBeenCalledWith({
        donsetch_url: SAVED_ENDPOINT,
        donsetch_api_key: "donsetch-secret",
      });
    });
    const testButton = screen.getByRole("button", { name: "Check saved connection" });
    await waitFor(() => expect(testButton).toBeEnabled());
    fireEvent.click(testButton);

    await waitFor(() => {
      expect(mockTestDonsetchConnection).toHaveBeenCalledTimes(1);
      expect(screen.getByText("Saved endpoint connection succeeded.")).toBeInTheDocument();
    });
  });

  it("sends an explicit empty key only when the saved key is cleared", async () => {
    mockGetSettings.mockResolvedValue(
      embeddedSettings({ donsetch_api_key_set: true }),
    );
    mockUpdateSettings.mockResolvedValue(
      embeddedSettings({ donsetch_api_key_set: false }),
    );
    renderSettingsPage();
    await openMaintenanceTab();

    fireEvent.click(screen.getByRole("button", { name: "Clear saved key" }));
    expect(mockUpdateSettings).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => {
      expect(mockUpdateSettings).toHaveBeenCalledWith({
        donsetch_url: SAVED_ENDPOINT,
        donsetch_api_key: "",
      });
    });
  });

  it("drops a typed key when the endpoint changes and does not resend it", async () => {
    mockGetSettings.mockResolvedValue(
      embeddedSettings({ donsetch_api_key_set: true }),
    );
    mockUpdateSettings.mockResolvedValue(
      embeddedSettings({
        donsetch_url: "https://other.example.test/mcp",
        donsetch_api_key_set: false,
      }),
    );
    renderSettingsPage();
    await openMaintenanceTab();

    const key = screen.getByLabelText("Bearer API key (optional)");
    fireEvent.change(key, { target: { value: "replacement-secret" } });
    fireEvent.change(screen.getByLabelText("Donsetch MCP endpoint"), {
      target: { value: "https://other.example.test/mcp" },
    });
    expect(key).toHaveValue("");
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => {
      expect(mockUpdateSettings).toHaveBeenCalledWith({
        donsetch_url: "https://other.example.test/mcp",
      });
    });
  });

  it("hides embedded key and test controls in standalone mode", async () => {
    mockGetSettings.mockResolvedValue(
      embeddedSettings({
        general_chat_embedded: false,
        donsetch_api_key_set: true,
      }),
    );
    renderSettingsPage();
    await openMaintenanceTab();

    expect(screen.queryByLabelText("Bearer API key (optional)")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Check saved connection" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Check public search and page read" })).not.toBeInTheDocument();
  });

  it("does not enable the test unless General Chat is saved and enabled", async () => {
    mockGetSettings.mockResolvedValue(
      embeddedSettings({ general_chat_enabled: false }),
    );
    renderSettingsPage();
    await openMaintenanceTab();

    expect(screen.getByRole("button", { name: "Check saved connection" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Check public search and page read" })).toBeDisabled();
  });

  it("shows a generic test error without exposing response details", async () => {
    mockTestDonsetchConnection.mockRejectedValue(
      new Error("raw service response details"),
    );
    renderSettingsPage();
    await openMaintenanceTab();

    fireEvent.click(screen.getByRole("button", { name: "Check saved connection" }));

    await waitFor(() => {
      expect(
        screen.getByText("Could not test the saved connection."),
      ).toBeInTheDocument();
    });
    expect(screen.queryByText("raw service response details")).not.toBeInTheDocument();
  });

  it("runs the explicit public search and read probe separately against saved settings", async () => {
    renderSettingsPage();
    await openMaintenanceTab();

    expect(screen.getByText(/Thinking and Instant modes configured in Settings/)).toBeInTheDocument();
    expect(screen.getByText(/Only local model endpoints are supported/)).toBeInTheDocument();
    expect(screen.getByText(/It does not search or read public pages/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check public search and page read" }));

    await waitFor(() => {
      expect(mockProbeDonsetchPublicAccess).toHaveBeenCalledTimes(1);
      expect(screen.getByText("Public search and page read succeeded.")).toBeInTheDocument();
    });
    expect(mockTestDonsetchConnection).not.toHaveBeenCalled();
    expect(screen.queryByText("Saved endpoint connection succeeded.")).not.toBeInTheDocument();
  });
});
