// Acceptance check for hidden-tab validation errors on the Settings page.
//
// Trace 1167-1255-settings-ui: AC7 / #1255 AC5.
//
// `validateForm()` populates `errors` for every tab, but the tab triggers
// carry only the unsaved-changes dot and a failed Save never switches the
// active tab — so an error that lives on a tab the operator is not looking
// at is invisible.
//
// RED at base, GREEN after the fix (the active tab switches to the first tab
// holding an error and that tab's trigger gets an accessible error marker).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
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
    <QueryClientProvider client={queryClient}>
      <SettingsPage />
    </QueryClientProvider>,
  );
}

/** The tab trigger whose visible label starts with `label`. */
function tabTrigger(label: string): HTMLElement {
  const trigger = screen
    .getAllByRole("tab")
    .find((node) => (node.textContent ?? "").trim().startsWith(label));
  if (!trigger) throw new Error(`No tab trigger labelled "${label}"`);
  return trigger;
}

/** Every aria-label on the trigger itself and on its descendants. */
function ariaLabels(node: HTMLElement): string {
  const own = node.getAttribute("aria-label") ?? "";
  const nested = Array.from(node.querySelectorAll("[aria-label]")).map(
    (child) => child.getAttribute("aria-label") ?? "",
  );
  return [own, ...nested].join(" | ");
}

describe("SettingsPage hidden-tab errors (AC7)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
    mockUpdateSettings.mockReset().mockResolvedValue(mockSettings);
    mockTestConnections.mockReset().mockResolvedValue({});
  });

  afterEach(() => {
    cleanup();
  });

  it("save with an error on a hidden tab reveals that tab", async () => {
    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });

    // The only invalid field lives on the Retrieval tab; the operator is on
    // the Overview tab and never sees it.
    act(() => {
      useSettingsStore.getState().updateFormField("retrieval_window", -1);
    });

    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(useSettingsStore.getState().errors.retrieval_window).toBeTruthy();

    // The active tab must switch to the first tab that holds an error...
    expect(tabTrigger("Retrieval")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("Reranking")).toBeInTheDocument();

    // ...and that tab's trigger must carry an accessible error indicator.
    expect(ariaLabels(tabTrigger("Retrieval"))).toMatch(/errors? in Retrieval/i);
  });
});
