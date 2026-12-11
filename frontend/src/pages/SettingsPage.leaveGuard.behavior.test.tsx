import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mockSettings } from "@/fixtures/settings";
import { useSettingsStore } from "@/stores/useSettingsStore";
import { useNavigationGuardStore } from "@/stores/useNavigationGuardStore";

const { mockGetSettings } = vi.hoisted(() => ({ mockGetSettings: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, getSettings: mockGetSettings };
});
vi.mock("@/hooks/useHealthCheck", () => ({ useHealthCheck: () => ({ backend: true, embeddings: true, chat: true, loading: false, lastChecked: null }) }));
vi.mock("@/components/ui/tabs", async () => {
  const ReactMod = await import("react");
  const ValueCtx = ReactMod.createContext<string>("");
  const ChangeCtx = ReactMod.createContext<(v: string) => void>(() => {});
  return {
    Tabs: ({ value, onValueChange, children }: { value: string; onValueChange: (v: string) => void; children: React.ReactNode }) => ReactMod.createElement(ValueCtx.Provider, { value }, ReactMod.createElement(ChangeCtx.Provider, { value: onValueChange }, children)),
    TabsList: ({ children }: { children: React.ReactNode }) => ReactMod.createElement("div", null, children),
    TabsTrigger: ({ value, children, ...rest }: { value: string; children: React.ReactNode; [key: string]: unknown }) => {
      const onValueChange = ReactMod.useContext(ChangeCtx);
      const active = ReactMod.useContext(ValueCtx);
      return ReactMod.createElement("button", { role: "tab", "aria-selected": active === value, onClick: () => onValueChange(value), ...rest }, children);
    },
    TabsContent: ({ value, children }: { value: string; children: React.ReactNode }) => ReactMod.useContext(ValueCtx) === value ? ReactMod.createElement("div", null, children) : null,
  };
});
import SettingsPage from "@/pages/SettingsPage";

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={queryClient}><SettingsPage /></QueryClientProvider>);
}

describe("SettingsPage leave guard behavior", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    useNavigationGuardStore.getState().setConfirmLeave(null);
    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
  });
  afterEach(() => {
    cleanup();
    useNavigationGuardStore.getState().setConfirmLeave(null);
  });

  it("prompts for dirty anchor navigation and prevents navigation when declined", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });
    act(() => useSettingsStore.getState().updateFormField("retrieval_top_k", 99));

    const link = document.createElement("a");
    link.href = "/next";
    document.body.append(link);
    const event = new MouseEvent("click", { bubbles: true, cancelable: true });
    link.dispatchEvent(event);

    expect(confirm).toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(true);
    expect(useNavigationGuardStore.getState().confirmLeave?.()).toBe(false);
    link.remove();
  });

  it("confirms before discarding changes", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(false);
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });
    act(() => useSettingsStore.getState().updateFormField("retrieval_top_k", 99));
    fireEvent.click(screen.getByRole("button", { name: "Discard unsaved changes" }));
    expect(useSettingsStore.getState().formData.retrieval_top_k).toBe(99);
  });
});
