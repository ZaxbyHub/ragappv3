// Unfrozen evidence test (4.5 review R1, C19): badge service-name texts are
// unique PAGE-WIDE, not only inside the Overview card — the frozen C19 check
// scopes its getByText to the card and to the header; this pins that no third
// surface carries an exact "Backend" / "Embeddings" / "Chat" leaf text.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mockSettings } from "@/fixtures/settings";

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
    lastChecked: new Date("2024-05-07T10:00:00Z"),
  }),
}));

vi.mock("@/components/ui/tabs", async () => {
  const ReactMod = await import("react");
  const ValueCtx = ReactMod.createContext<string>("");
  const ChangeCtx = ReactMod.createContext<(v: string) => void>(() => {});
  return {
    Tabs: ({ value, onValueChange, children }: { value: string; onValueChange: (v: string) => void; children: React.ReactNode }) =>
      ReactMod.createElement(
        ValueCtx.Provider,
        { value },
        ReactMod.createElement(ChangeCtx.Provider, { value: onValueChange }, children),
      ),
    TabsList: ({ children }: { children: React.ReactNode }) => ReactMod.createElement("div", null, children),
    TabsTrigger: ({ value, children, ...rest }: { value: string; children: React.ReactNode; [key: string]: unknown }) => {
      const onValueChange = ReactMod.useContext(ChangeCtx);
      const active = ReactMod.useContext(ValueCtx);
      return ReactMod.createElement(
        "button",
        { role: "tab", "aria-selected": active === value, onClick: () => onValueChange(value), ...rest },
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

/** Count elements whose IMMEDIATE text nodes equal `label` (TL's matcher
 *  `content` is the element's own text-node children, not descendants — so a
 *  wrapper around a badge does not match, and the badge itself (svg + text)
 *  does). `queryAllByText` so inactive tabs (zero matches) count as 0
 *  instead of throwing. */
function leafExactCount(label: string): number {
  return screen.queryAllByText((content) => content.trim() === label).length;
}

describe("SettingsPage health badge uniqueness (page-wide)", () => {
  beforeEach(() => {
    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
    mockUpdateSettings.mockReset().mockResolvedValue(mockSettings);
    mockTestConnections.mockReset().mockResolvedValue({});
  });

  afterEach(() => cleanup());

  it("renders each badge service name as exactly one leaf text on the whole page", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <SettingsPage />
      </QueryClientProvider>,
    );
    await screen.findByRole("tab", { name: /overview/i });

    expect(leafExactCount("Backend")).toBe(1);
    expect(leafExactCount("Embeddings")).toBe(1);
    expect(leafExactCount("Chat")).toBe(1);

    // and the lowercase state words exist as standalone leaves (PC-6)
    expect(leafExactCount("ok")).toBe(3);
    // the legacy row names must not exist anywhere
    expect(screen.queryByText("Embedding service")).toBeNull();
    expect(screen.queryByText("Chat service")).toBeNull();
    // exactly one Last checked on the page
    expect(screen.getAllByText(/Last checked/i)).toHaveLength(1);
  });

  it("never renders a duplicate badge on any tab, not only the default one (F-011)", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <SettingsPage />
      </QueryClientProvider>,
    );
    await screen.findByRole("tab", { name: /overview/i });

    // The page-wide claim must hold in every tab state: the mocked TabsContent
    // only renders the active panel, so a duplicate planted on another tab
    // would be invisible to a default-tab-only assertion. Overview is the one
    // home for health — exactly one per label there, ZERO everywhere else.
    const tabs = [/overview/i, /models/i, /documents/i, /retrieval/i, /wiki/i, /maintenance/i];
    for (const name of tabs) {
      fireEvent.click(screen.getByRole("tab", { name }));
      const expected = String(name) === "/overview/i" ? 1 : 0;
      for (const label of ["Backend", "Embeddings", "Chat"]) {
        expect(
          leafExactCount(label),
          `tab ${String(name)} must ${expected === 1 ? "have exactly one" : "have zero"} "${label}"`,
        ).toBe(expected);
      }
    }

    // Overview remains the one home for health.
    fireEvent.click(screen.getByRole("tab", { name: /overview/i }));
    expect(leafExactCount("Backend")).toBe(1);
    expect(leafExactCount("Embeddings")).toBe(1);
    expect(leafExactCount("Chat")).toBe(1);
  });
});
