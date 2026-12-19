// Acceptance checks for the Settings page's "one home per setting" rule.
//
// Trace 1167-1255-settings-ui: AC1 / #1167 AC1, AC10 / #1255 AC8 and
// AC11 / #1255 AC9.
//
// At base the reranker pair (`reranker_url`, `reranker_model`) renders on
// BOTH the Models tab and the Retrieval tab, and `FIELD_TAB` in the store
// maps the pair (plus `retrieval_top_k` and the `embedding_*` fields) to a
// tab that does not render them.
//
// The checks below identify each tab's field editors BEHAVIOURALLY: every
// write the page makes goes through the store's `updateFormField`, so the
// check drives each control on the active tab and records which field it
// writes. Nothing here depends on DOM ids or label copy, so a fix that
// moves a field to another tab — or renames its control — is still caught.
//
// RED at base, GREEN after the fix.

import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mockSettings } from "@/fixtures/settings";
import {
  FIELD_TAB,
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
    // The Wiki and Maintenance tabs reach for these on mount.
    listWikiJobs: vi.fn().mockResolvedValue([]),
    testCuratorConnection: vi.fn().mockResolvedValue({ ok: true }),
    toggleVaultEnrichment: vi.fn().mockResolvedValue({}),
    getVault: vi.fn().mockResolvedValue({}),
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

// Radix Tabs cannot be activated via fireEvent.click in jsdom; the mock
// renders only the active tab's content and mirrors Radix's aria-selected.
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
      return active === value
        ? ReactMod.createElement("div", { "data-tab-content": value }, children)
        : null;
    },
  };
});

// Radix Select cannot be opened in jsdom; the mock keeps every option in the
// DOM as a button so the probe can pick one and observe the field it writes.
vi.mock("@/components/ui/select", async () => {
  const ReactMod = await import("react");
  const Ctx = ReactMod.createContext<(v: string) => void>(() => {});
  return {
    Select: ({
      children,
      onValueChange,
    }: {
      children: React.ReactNode;
      onValueChange?: (v: string) => void;
    }) =>
      ReactMod.createElement(
        Ctx.Provider,
        { value: onValueChange ?? (() => {}) },
        ReactMod.createElement("div", { "data-select": "true" }, children),
      ),
    SelectTrigger: ({
      children,
      ...rest
    }: {
      children: React.ReactNode;
      [key: string]: unknown;
    }) => ReactMod.createElement("button", { type: "button", ...rest }, children),
    SelectValue: () => null,
    SelectContent: ({ children }: { children: React.ReactNode }) =>
      ReactMod.createElement("div", null, children),
    SelectItem: ({
      value,
      children,
    }: {
      value: string;
      children: React.ReactNode;
    }) => {
      const onValueChange = ReactMod.useContext(Ctx);
      return ReactMod.createElement(
        "button",
        {
          type: "button",
          "data-select-item": value,
          onClick: () => onValueChange(value),
        },
        children,
      );
    },
    SelectGroup: ({ children }: { children: React.ReactNode }) =>
      ReactMod.createElement("div", null, children),
    SelectLabel: ({ children }: { children: React.ReactNode }) =>
      ReactMod.createElement("div", null, children),
    SelectSeparator: () => null,
  };
});

import SettingsPage from "@/pages/SettingsPage";

const TAB_LABELS: ReadonlyArray<readonly [string, string]> = [
  ["overview", "Overview"],
  ["models", "Models"],
  ["documents", "Documents"],
  ["retrieval", "Retrieval"],
  ["wiki", "Wiki & Curator"],
  ["maintenance", "Maintenance"],
];

/** A control on the active tab that can be driven to write one field. */
type Probe =
  | { kind: "text"; el: HTMLElement }
  | { kind: "toggle"; el: HTMLElement }
  | { kind: "select"; el: HTMLElement };

const writes: string[] = [];
let originalUpdateFormField: SettingsState["updateFormField"];

/** Every control of the active tab, in DOM order. */
function collectProbes(): Probe[] {
  const panel = document.querySelector("[data-tab-content]");
  if (!panel) throw new Error("No active tab panel");
  const probes: Probe[] = [];
  panel.querySelectorAll("input, textarea").forEach((node) => {
    const type = (node as HTMLInputElement).type;
    if (type === "checkbox" || type === "radio") {
      probes.push({ kind: "toggle", el: node as HTMLElement });
    } else {
      probes.push({ kind: "text", el: node as HTMLElement });
    }
  });
  // Radix renders checkboxes and the Models tab's radio groups as buttons.
  panel.querySelectorAll('[role="checkbox"], [role="radio"]').forEach((node) => {
    probes.push({ kind: "toggle", el: node as HTMLElement });
  });
  panel.querySelectorAll("div[data-select]").forEach((node) => {
    const items = node.querySelectorAll("button[data-select-item]");
    if (items.length > 0) probes.push({ kind: "select", el: node as HTMLElement });
  });
  return probes;
}

/** Drives one control and returns the field it wrote, if any. */
function probeField(probe: Probe): string | null {
  writes.length = 0;
  act(() => {
    if (probe.kind === "toggle") {
      fireEvent.click(probe.el);
      return;
    }
    if (probe.kind === "select") {
      const items = Array.from(
        probe.el.querySelectorAll("button[data-select-item]"),
      );
      for (const item of items) {
        writes.length = 0;
        fireEvent.click(item);
        if (writes.length > 0) return;
      }
      return;
    }
    fireEvent.change(probe.el, { target: { value: "700001" } });
    // NumberInput commits on blur.
    fireEvent.blur(probe.el);
  });
  return writes[0] ?? null;
}

/** Restores the pristine form so the next probe sees the same DOM. */
function resetForm() {
  act(() => {
    useSettingsStore.getState().initializeForm(mockSettings);
  });
}

function activateTab(label: string) {
  const trigger = screen
    .getAllByRole("tab")
    .find((node) => (node.textContent ?? "").trim().startsWith(label));
  if (!trigger) throw new Error(`No tab trigger labelled "${label}"`);
  fireEvent.click(trigger);
}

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

/**
 * Maps every field that has an editor to the tabs that render it.
 * Computed once per file and shared by the three checks.
 */
let cachedHomes: Promise<Map<string, string[]>> | null = null;

function fieldHomes(): Promise<Map<string, string[]>> {
  if (cachedHomes) return cachedHomes;
  cachedHomes = (async () => {
    renderSettingsPage();
    await screen.findByRole("tab", { name: /overview/i });
    const homes = new Map<string, string[]>();
    for (const [tab, label] of TAB_LABELS) {
      activateTab(label);
      resetForm();
      const probes = collectProbes();
      for (let index = 0; index < probes.length; index += 1) {
        resetForm();
        const fresh = collectProbes();
        const probe = fresh[index];
        if (!probe) continue;
        const field = probeField(probe);
        if (!field) continue;
        const tabs = homes.get(field) ?? [];
        if (!tabs.includes(tab)) tabs.push(tab);
        homes.set(field, tabs);
      }
    }
    cleanup();
    return homes;
  })();
  return cachedHomes;
}

/** Fields the probe MUST identify, so a broken probe cannot pass silently. */
const MUST_FIND = [
  "reranker_url",
  "reranker_model",
  "retrieval_top_k",
  "chunk_size_chars",
  "hybrid_alpha",
  "llm_topology",
  "multimodal_allowed_model_origins",
  "wiki_enabled",
  "draft_room_enabled",
];

describe("SettingsPage one home per setting (AC1 / AC10 / AC11)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    writes.length = 0;
    originalUpdateFormField = useSettingsStore.getState().updateFormField;
    useSettingsStore.setState({
      updateFormField: ((
        field: Parameters<SettingsState["updateFormField"]>[0],
        value: unknown,
      ) => {
        writes.push(field as string);
        (
          originalUpdateFormField as (
            f: Parameters<SettingsState["updateFormField"]>[0],
            v: unknown,
          ) => void
        )(field, value);
      }) as SettingsState["updateFormField"],
    });

    mockGetSettings.mockReset().mockResolvedValue(mockSettings);
    mockUpdateSettings.mockReset().mockResolvedValue(mockSettings);
    mockTestConnections.mockReset().mockResolvedValue({});
  });

  afterEach(() => {
    cleanup();
    useSettingsStore.setState({ updateFormField: originalUpdateFormField });
  });

  afterAll(() => {
    cleanup();
  });

  it(
    "renders each setting on exactly one tab",
    async () => {
      const homes = await fieldHomes();

      // The probe must have identified the editors it claims to.
      for (const field of MUST_FIND) {
        expect(homes.has(field)).toBe(true);
      }

      const shared = Array.from(homes.entries())
        .filter(([, tabs]) => tabs.length > 1)
        .map(([field, tabs]) => `${field} renders on ${tabs.join(" + ")}`);
      expect(shared).toEqual([]);
    },
    60000,
  );

  it(
    "every setting is edited on exactly one tab",
    async () => {
      const homes = await fieldHomes();

      for (const field of MUST_FIND) {
        expect(homes.has(field)).toBe(true);
      }

      // The reranker pair lives on the Models lane only — never on Retrieval.
      expect(homes.get("reranker_url")).toEqual(["models"]);
      expect(homes.get("reranker_model")).toEqual(["models"]);

      const shared = Array.from(homes.entries())
        .filter(([, tabs]) => tabs.length > 1)
        .map(([field, tabs]) => `${field} renders on ${tabs.join(" + ")}`);
      expect(shared).toEqual([]);
    },
    60000,
  );

  it(
    "FIELD_TAB matches the tab that renders each field",
    async () => {
      const homes = await fieldHomes();

      for (const field of MUST_FIND) {
        expect(homes.has(field)).toBe(true);
      }

      const mismatches: string[] = [];
      for (const [field, tabs] of homes.entries()) {
        for (const tab of tabs) {
          const mapped = FIELD_TAB[field];
          if (mapped !== tab) {
            mismatches.push(`${field} renders on ${tab} but FIELD_TAB says ${mapped}`);
          }
        }
      }
      expect(mismatches).toEqual([]);
    },
    60000,
  );
});
