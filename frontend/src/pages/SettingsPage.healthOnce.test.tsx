// Acceptance check for the Settings page's service-health surface.
//
// Trace 1167-1255-settings-ui: AC19 / #1255 AC17.
//
// The health snapshot is rendered TWICE: the page header carries a
// `ConnectionStatusBadges` row plus its own "Last checked" line, and the
// Overview tab's "Service health" card renders StatusDot rows plus a second
// "Last checked" line.
//
// RED at base, GREEN after the fix (the header carries no health badges, the
// Overview card renders the badges in place of the StatusDot rows, and
// exactly one "Last checked" text remains on the page).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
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

// A health snapshot with a timestamp, so the "Last checked" lines render.
// Mutable so one test can exercise all three visible states (ok / down /
// checking) — PC-6: textual state must survive the badge migration.
const { healthState } = vi.hoisted(() => ({
  healthState: {
    backend: true,
    embeddings: true,
    chat: true,
    loading: false,
    lastChecked: new Date("2024-05-07T10:00:00Z") as Date | null,
  },
}));
vi.mock("@/hooks/useHealthCheck", () => ({
  useHealthCheck: () => healthState,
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

/** The page-header row (the title chip plus the header actions). */
function pageHeader(): HTMLElement {
  const heading = screen.getByRole("heading", { level: 1, name: "Settings" });
  const header = heading.parentElement?.parentElement;
  if (!header) throw new Error("Page header not found");
  return header;
}

/** The Overview tab's "Service health" card. */
function serviceHealthCard(): HTMLElement {
  const title = screen.getByText("Service health");
  let node: HTMLElement | null = title;
  let headerish: HTMLElement | null = null;
  while (node) {
    const buttons = Array.from(node.querySelectorAll("button"));
    if (
      buttons.some((b) => (b.textContent ?? "").includes("Test connections"))
    ) {
      headerish = node;
      break;
    }
    node = node.parentElement;
  }
  // The card header carries the title and the test button; the card itself
  // is its parent.
  const card = headerish?.parentElement;
  if (!card) throw new Error("Service health card not found");
  return card;
}

describe("SettingsPage service health (AC19)", () => {
  beforeEach(() => {
    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
    mockUpdateSettings.mockReset().mockResolvedValue(mockSettings);
    mockTestConnections.mockReset().mockResolvedValue({});
  });

  afterEach(() => {
    cleanup();
  });

  it("service health renders once", async () => {
    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });

    // The page header must not carry a health surface of its own.
    expect(within(pageHeader()).queryByText("Backend")).toBeNull();
    expect(within(pageHeader()).queryByText("Embeddings")).toBeNull();
    expect(within(pageHeader()).queryByText("Chat")).toBeNull();

    // The Overview card renders the badges in place of the StatusDot rows.
    const card = serviceHealthCard();
    expect(within(card).getByText("Backend")).toBeInTheDocument();
    expect(within(card).getByText("Embeddings")).toBeInTheDocument();
    expect(within(card).getByText("Chat")).toBeInTheDocument();
    expect(within(card).queryByText("Embedding service")).toBeNull();
    expect(within(card).queryByText("Chat service")).toBeNull();

    // Exactly one "Last checked" line on the page.
    expect(screen.getAllByText(/Last checked/i)).toHaveLength(1);

    // PC-6: the visible textual state survives the badge migration — all
    // three services read "ok" in this snapshot (standalone words, not
    // colour-only badges).
    expect(within(card).getAllByText(/^ok$/)).toHaveLength(3);

    // embeddings down → one "down" word beside the still-present badge.
    cleanup();
    healthState.embeddings = false;
    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });
    const downCard = serviceHealthCard();
    expect(within(downCard).getByText("Embeddings")).toBeInTheDocument();
    expect(within(downCard).getAllByText(/^down$/)).toHaveLength(1);
    expect(within(downCard).getAllByText(/^ok$/)).toHaveLength(2);

    // loading → "checking" words (badge label may read "Checking"; the
    // status word itself is lowercase, matching the StatusDot contract).
    cleanup();
    healthState.embeddings = true;
    healthState.loading = true;
    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });
    const loadingCard = serviceHealthCard();
    // Exact per-service count: every one of the three services must show
    // its own "checking" word while loading (PC-6; r2 TINF-003 — the old
    // >=1 lower bound let a single checking row pass).
    expect(within(loadingCard).getAllByText(/^checking$/).length).toBe(3);

    // restore the snapshot for any later consumer of this module state
    cleanup();
    healthState.loading = false;
  });
});
