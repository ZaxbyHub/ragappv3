/**
 * @vitest-environment jsdom
 *
 * Issue #1254 AC10 (U-03): the Preview highlighter marks whole-word,
 * non-stopword query terms only — no stopwords ("The", "is"), no substrings
 * (the "is" inside "register"), and edge punctuation is trimmed from a token
 * ("operators?" still marks "Operators"). The store/UI mocks and the
 * `openPreview` harness mirror the UI-036 block in RightPane.test.tsx.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { RightPane } from "./RightPane";
import * as useChatStoreModule from "@/stores/useChatStore";
import { getChunkContext } from "@/lib/api";

// jsdom does not implement scrollIntoView; the evidence-selection scroll
// effect fires it from a timer, so stub it before any test renders.
Element.prototype.scrollIntoView = vi.fn();

// Mock the stores
vi.mock("@/stores/useChatStore", () => {
  const chatStoreMock: any = vi.fn();
  chatStoreMock.getState = () => {
    const state = chatStoreMock() ?? {};
    const messagesById: Record<string, any> = {};
    for (const m of state.messages ?? []) {
      if (m?.id) messagesById[String(m.id)] = m;
    }
    return { ...state, messagesById };
  };
  const messagesFromMock = (): any[] => {
    const state = chatStoreMock();
    return state?.messages ?? [];
  };
  const useChatMessagesMock = vi.fn(messagesFromMock);
  const useLastCompletedAssistantSourcesMock = vi.fn(() => {
    const messages = messagesFromMock();
    for (let i = messages.length - 1; i >= 0; i--) {
      const msg = messages[i];
      if (msg?.role === "assistant" && msg?.sources) return msg.sources;
    }
    return undefined;
  });
  const useLastUserContentMock = vi.fn(() => {
    const messages = messagesFromMock();
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i]?.role === "user") return messages[i].content ?? "";
    }
    return "";
  });
  const useSourcesForSourceIdMock = vi.fn((sourceId?: string) => {
    if (!sourceId) return undefined;
    const messages = messagesFromMock();
    for (const msg of messages) {
      if (msg?.sources?.some((s: any) => s?.id === sourceId)) {
        return msg.sources;
      }
    }
    return undefined;
  });
  const useCompletedAssistantMessageIdsKeyMock = vi.fn(() => {
    const messages = messagesFromMock();
    const ids = messages
      .filter((m: any) => m?.role === "assistant")
      .map((m: any) => m.id ?? "");
    return JSON.stringify(ids);
  });
  const useLastCompletedAssistantWikiRefsMock = vi.fn(() => undefined);
  const useLastCompletedAssistantKmsRefsMock = vi.fn(() => undefined);
  // Issue #965: one-line stub (sibling pattern) — the real selector's
  // scan-back is pinned in useChatStore.selectors.test.ts and the dedicated
  // c09 pane suite; no assertion in this file observes its output.
  const useLastCompletedAssistantCitationConfidenceMock = vi.fn(() => undefined);
  const useStreamingCandidateSourcesMock = vi.fn(() => {
    const state = chatStoreMock() ?? {};
    const id = (state as { streamingMessageId?: string }).streamingMessageId;
    if (!id) return undefined;
    const messages = messagesFromMock();
    return messages.find((m: any) => m?.id === id)?.candidateSources;
  });
  return {
    useChatStore: chatStoreMock,
    useChatMessages: useChatMessagesMock,
    useLastCompletedAssistantSources: useLastCompletedAssistantSourcesMock,
    useLastCompletedAssistantWikiRefs: useLastCompletedAssistantWikiRefsMock,
    useLastCompletedAssistantKmsRefs: useLastCompletedAssistantKmsRefsMock,
    useLastCompletedAssistantCitationConfidence: useLastCompletedAssistantCitationConfidenceMock,
    useLastUserContent: useLastUserContentMock,
    useSourcesForSourceId: useSourcesForSourceIdMock,
    useCompletedAssistantMessageIdsKey: useCompletedAssistantMessageIdsKeyMock,
    useStreamingCandidateSources: useStreamingCandidateSourcesMock,
    parseCompletedAssistantIds: (key: string) => {
      if (!key) return [];
      try { const p = JSON.parse(key); return Array.isArray(p) ? p.map(String) : []; } catch { return []; }
    },
  };
});

vi.mock("@/stores/useChatShellStore", () => ({
  useChatShellStore: vi.fn(() => ({
    selectedEvidenceSource: null,
    setSelectedEvidenceSource: vi.fn(),
    activeRightTab: "evidence",
    setActiveRightTab: vi.fn(),
  })),
}));

vi.mock("@/lib/api", () => ({
  getChunkContext: vi.fn().mockResolvedValue({
    id: "src-1",
    file_id: "1",
    filename: "doc.pdf",
    chunk_index: 0,
    chunk_text: "Snippet content",
    context_text: "Expanded source context",
    context_source: "parent_window",
  }),
  getArtifactRawBlob: vi.fn().mockResolvedValue(
    new Blob(["fake-png"], { type: "image/png" })
  ),
}));

// Mock UI components with proper interactivity
const mockOnValueChange = vi.fn();

vi.mock("@/components/ui/tabs", () => ({
  Tabs: ({ children, value, onValueChange }: any) => {
    // Store callback for tests
    if (onValueChange) {
      mockOnValueChange.mockImplementation(onValueChange);
    }
    return (
      <div data-testid="tabs" data-value={value}>
        {children}
      </div>
    );
  },
  TabsList: ({ children }: any) => <div data-testid="tabs-list">{children}</div>,
  TabsTrigger: ({ children, value, disabled, onClick, ...props }: any) => (
    <button
      data-testid={`tab-${value}`}
      disabled={disabled}
      onClick={onClick}
      {...props}
    >
      {children}
    </button>
  ),
  TabsContent: ({ children, value }: any) => (
    <div data-testid={`tab-content-${value}`}>{children}</div>
  ),
}));

vi.mock("@/components/ui/scroll_area", () => ({
  ScrollArea: ({ children }: any) => <div data-testid="scroll-area">{children}</div>,
}));

vi.mock("@/components/ui/button", () => ({
  Button: ({ children, onClick, variant, size, ...props }: any) => (
    <button
      data-testid={props["data-testid"]}
      onClick={onClick}
      {...props}
    >
      {children}
    </button>
  ),
}));

const mockUseChatStore = useChatStoreModule.useChatStore as unknown as ReturnType<
  typeof vi.fn
>;

// Test helpers
const createMockSource = (overrides = {}) => ({
  id: `source-${Math.random().toString(36).substr(2, 9)}`,
  filename: "test-document.pdf",
  snippet: "This is a test snippet for the document",
  score: 0.15,
  score_type: "distance" as const,
  ...overrides,
});

const createMockMessage = (overrides = {}) => ({
  id: `msg-${Math.random().toString(36).substr(2, 9)}`,
  role: "user" as const,
  content: "Test message content",
  ...overrides,
});

describe("RightPane Preview highlight (issue #1254 AC10)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockOnValueChange.mockClear();
  });

  const openPreview = async (query: string, contextText: string, snippet: string) => {
    vi.mocked(getChunkContext).mockResolvedValue({
      id: "src-1",
      file_id: "1",
      filename: "doc.pdf",
      chunk_index: 0,
      chunk_text: "Snippet content",
      context_text: contextText,
      context_source: "parent_window",
    });
    const sources = [createMockSource({ id: "src-1", filename: "doc.pdf", snippet })];
    mockUseChatStore.mockReturnValue({
      messages: [
        createMockMessage({ role: "user", content: query }),
        createMockMessage({ role: "assistant", content: "response", sources }),
      ],
      expandedSources: new Set(),
    });

    const { container } = render(<RightPane />);
    const sourceButton = screen.getAllByRole("button").find((btn) =>
      btn.textContent?.includes("doc.pdf")
    );
    fireEvent.click(sourceButton!);
    await waitFor(() => {
      expect(screen.getByText("Jump to answer")).toBeInTheDocument();
    });
    const marks = () =>
      Array.from(container.querySelectorAll("mark:not([data-support-span])")).map(
        (m) => m.textContent
      );
    return { marks };
  };

  it("highlights whole-word non-stopword query terms only", async () => {
    const { marks } = await openPreview(
      "What is the coolant interval for operators?",
      "The coolant interval is 500 hours. Operators must log every top-up in the maintenance register and flag any pressure drop.",
      "Older notes"
    );
    await waitFor(() => {
      expect(marks()).toEqual(["coolant", "interval", "Operators"]);
    });
  });

  // Review F-001 (PR #1263): the cases below each place a query term INSIDE a
  // longer word, so dropping the whole-word lookarounds in
  // highlightQueryTerms marks the substring and fails the assertion.
  it("never marks a query term inside a longer word", async () => {
    const { marks } = await openPreview(
      "interval",
      "Intervals vary; the interval_x flag, interval9 and preinterval differ from the interval itself.",
      "Older notes"
    );
    await waitFor(() => {
      expect(marks()).toEqual(["interval"]);
    });
  });

  it("treats Unicode letters as word characters on both sides of a match", async () => {
    const { marks } = await openPreview(
      // "stra" touches a following "ß" and "ber" a preceding "ü": an
      // ASCII-only boundary class would mark both.
      "café über stra ber",
      "Le café et les cafés; Über alles, nicht übermäßig, ein Überblick an der Straße.",
      "Older notes"
    );
    await waitFor(() => {
      expect(marks()).toEqual(["café", "Über"]);
    });
  });

  it("de-duplicates repeated query terms and still marks each whole-word occurrence once", async () => {
    const { marks } = await openPreview(
      "Coolant coolant COOLANT",
      "Coolant first, coolants never, then coolant again.",
      "Older notes"
    );
    await waitFor(() => {
      expect(marks()).toEqual(["Coolant", "coolant"]);
    });
  });

  it("keeps inner punctuation in a token and still requires whole-word edges", async () => {
    const { marks } = await openPreview(
      "config.json",
      "Open config.json now, not myconfig.json, config.jsonl or configXjson.",
      "Older notes"
    );
    await waitFor(() => {
      expect(marks()).toEqual(["config.json"]);
    });
  });
});
