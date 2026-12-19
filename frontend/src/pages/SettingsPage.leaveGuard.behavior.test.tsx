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

  it("confirms before discarding changes, with discard-specific copy (F-006)", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });
    act(() => useSettingsStore.getState().updateFormField("retrieval_top_k", 99));
    fireEvent.click(screen.getByRole("button", { name: "Discard unsaved changes" }));
    // The confirm must use the discard copy, not the leave-page warning
    // (feedback F-006).
    expect(confirm).toHaveBeenCalledWith("Discard your unsaved settings changes?");
    expect(useSettingsStore.getState().formData.retrieval_top_k).toBe(99);
  });

  it("does not prompt for same-document fragment links like the skip link (FB-002)", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });
    act(() => useSettingsStore.getState().updateFormField("retrieval_top_k", 99));

    const skip = document.createElement("a");
    skip.setAttribute("href", "#main-content");
    document.body.append(skip);
    const event = new MouseEvent("click", { bubbles: true, cancelable: true });
    skip.dispatchEvent(event);

    expect(confirm).not.toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(false);
    skip.remove();
  });

  it("does not prompt for modifier-click (new tab) navigation (FB-002)", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });
    act(() => useSettingsStore.getState().updateFormField("retrieval_top_k", 99));

    const link = document.createElement("a");
    link.setAttribute("href", "/next");
    document.body.append(link);
    const event = new MouseEvent("click", {
      bubbles: true,
      cancelable: true,
      ctrlKey: true,
    });
    link.dispatchEvent(event);

    expect(confirm).not.toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(false);
    link.remove();
  });

  it("does not prompt for target=_blank links (FB-002)", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });
    act(() => useSettingsStore.getState().updateFormField("retrieval_top_k", 99));

    const link = document.createElement("a");
    link.setAttribute("href", "https://example.com/docs");
    link.setAttribute("target", "_blank");
    document.body.append(link);
    const event = new MouseEvent("click", { bubbles: true, cancelable: true });
    link.dispatchEvent(event);

    expect(confirm).not.toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(false);
    link.remove();
  });

  it("does not prompt for download links (FB-002)", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });
    act(() => useSettingsStore.getState().updateFormField("retrieval_top_k", 99));

    const link = document.createElement("a");
    link.setAttribute("href", "/settings-export.json");
    link.setAttribute("download", "");
    document.body.append(link);
    const event = new MouseEvent("click", { bubbles: true, cancelable: true });
    link.dispatchEvent(event);

    expect(confirm).not.toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(false);
    link.remove();
  });

  it("does not prompt when another handler already prevented the event (FB-002)", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    // Register BEFORE the page mounts so this capture listener runs first
    // and the guard sees defaultPrevented already set.
    const earlier = (event: Event) => event.preventDefault();
    document.addEventListener("click", earlier, true);
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });
    act(() => useSettingsStore.getState().updateFormField("retrieval_top_k", 99));

    const link = document.createElement("a");
    link.setAttribute("href", "/next");
    document.body.append(link);
    const event = new MouseEvent("click", { bubbles: true, cancelable: true });
    link.dispatchEvent(event);
    document.removeEventListener("click", earlier, true);

    expect(confirm).not.toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(true);
    link.remove();
  });

  it("blocks beforeunload while dirty and releases the listener when clean (FB-003)", async () => {
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });

    const dispatchBeforeUnload = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };

    expect(dispatchBeforeUnload()).toBe(false);
    act(() => useSettingsStore.getState().updateFormField("retrieval_top_k", 99));
    expect(dispatchBeforeUnload()).toBe(true);

    act(() => useSettingsStore.getState().discard());
    expect(dispatchBeforeUnload()).toBe(false);
  });

  it("hidden unified-topology fields do not arm the guard or the dirty dot (F-005)", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderPage();
    await screen.findByRole("tab", { name: /overview/i });

    const clickLink = () => {
      const link = document.createElement("a");
      link.setAttribute("href", "/elsewhere");
      document.body.append(link);
      const event = new MouseEvent("click", { bubbles: true, cancelable: true });
      link.dispatchEvent(event);
      link.remove();
      return event.defaultPrevented;
    };

    // Unified topology: instant_chat_url is excluded from the save payload,
    // so an edit to it must not arm the leave guard or the Models dirty dot.
    act(() => {
      const state = useSettingsStore.getState();
      const loaded = { ...state.formData, llm_topology: "unified" as const };
      useSettingsStore.setState({
        formData: { ...loaded, instant_chat_url: "http://changed" },
        loadedFormData: loaded,
      });
    });
    expect(useNavigationGuardStore.getState().confirmLeave).toBeNull();
    expect(screen.queryByLabelText(/unsaved changes in models/i)).toBeNull();
    expect(clickLink()).toBe(false);
    expect(confirm).not.toHaveBeenCalled();

    // Control: the same edit under split topology is visible — guard and dot arm.
    act(() => {
      const state = useSettingsStore.getState();
      const loaded = {
        ...state.formData,
        llm_topology: "split" as const,
        instant_chat_url: "",
      };
      useSettingsStore.setState({
        formData: { ...loaded, instant_chat_url: "http://changed" },
        loadedFormData: loaded,
      });
    });
    expect(useNavigationGuardStore.getState().confirmLeave).not.toBeNull();
    expect(
      screen.getByLabelText(/unsaved changes in models/i),
    ).toBeInTheDocument();
    expect(clickLink()).toBe(true);
    expect(confirm).toHaveBeenCalled();
  });
});
