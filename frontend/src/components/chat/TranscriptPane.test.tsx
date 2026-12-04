// frontend/src/components/chat/TranscriptPane.test.tsx
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TranscriptPane, Composer, EmptyTranscript } from "./TranscriptPane";
import { useChatStore } from "@/stores/useChatStore";
import { useVaultStore } from "@/stores/useVaultStore";

// Mock ResizeObserver for Radix UI ScrollArea
class MockResizeObserver {
  observe = vi.fn();
  unobserve = vi.fn();
  disconnect = vi.fn();
}
global.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;

// Shared mock state — must be hoisted so vi.mock factories can close over it
const mockChatState = vi.hoisted(() => ({
  messageIds: [] as string[],
  messagesById: {} as Record<string, any>,
  input: "",
  isStreaming: false,
  streamingMessageId: null as string | null,
  inputError: null as string | null,
  expandedSources: new Set<string>(),
  activeChatId: null as string | null,
  abortFn: null,
  setInput: vi.fn(),
  setIsStreaming: vi.fn(),
  setAbortFn: vi.fn(),
  setInputError: vi.fn(),
  addMessage: vi.fn(),
  updateMessage: vi.fn(),
  appendToMessage: vi.fn(),
  removeMessagesFrom: vi.fn(),
  stopStreaming: vi.fn(),
  loadChat: vi.fn(),
  newChat: vi.fn(),
}));
const mockNavigate = vi.hoisted(() => vi.fn());
const mockAuthState = vi.hoisted(() => ({
  user: null as null | { full_name?: string | null; username?: string | null },
}));

// Mock the hooks and dependencies
vi.mock("@/stores/useChatStore", () => ({
  useChatStore: vi.fn((selector?: (s: typeof mockChatState) => unknown) =>
    typeof selector === "function" ? selector(mockChatState) : mockChatState
  ),
  useMessageIds: vi.fn(() => mockChatState.messageIds),
  useMessage: vi.fn((id: string) => mockChatState.messagesById[id]),
  useChatMessages: vi.fn(() =>
    mockChatState.messageIds.map((id) => mockChatState.messagesById[id])
  ),
  useChatInput: vi.fn(() => mockChatState.input),
  useChatIsStreaming: vi.fn(() => mockChatState.isStreaming),
  useChatInputError: vi.fn(() => mockChatState.inputError),
  useChatActiveChatId: vi.fn(() => mockChatState.activeChatId),
  useChatStreamingId: vi.fn(() => mockChatState.streamingMessageId),
  useStreamingMessageContentLength: vi.fn(() => {
    const id = mockChatState.streamingMessageId;
    if (!id) return 0;
    return (mockChatState.messagesById[id]?.content ?? "").length;
  }),
}));
vi.mock("@/stores/useVaultStore");
vi.mock("@/stores/useAuthStore", () => ({
  useAuthStore: vi.fn((selector?: (s: any) => unknown) => {
    return typeof selector === "function" ? selector(mockAuthState) : mockAuthState;
  }),
}));
vi.mock("@/stores/useChatShellStore", () => ({
  useChatShellStore: vi.fn((selector?: (s: any) => unknown) => {
    const state = {
      activeSessionId: null,
      activeSessionTitle: null,
      openRightPane: vi.fn(),
      closeRightPane: vi.fn(),
      setActiveRightTab: vi.fn(),
      activeRightTab: "evidence",
      selectedEvidenceSource: null,
      setSelectedEvidenceSource: vi.fn(),
    };
    return typeof selector === "function" ? selector(state) : state;
  }),
}));
vi.mock("@/hooks/useSendMessage");
import {
  checkSendAdmissionAsync,
  chatInputAdvisoryBlocked,
  subscribeChatInputCap,
  getChatInputCapSnapshot,
} from "@/hooks/useSendMessage";

// Issue #991: the cap-loader seam exports (auto-mocked below) get explicit
// shapes so the admission gate and the reactive cap behave deterministically.
vi.mocked(subscribeChatInputCap).mockImplementation(() => () => {});
vi.mocked(getChatInputCapSnapshot).mockReturnValue(20_000);
vi.mocked(checkSendAdmissionAsync).mockResolvedValue({ ok: true, cap: 20_000 } as never);
vi.mocked(chatInputAdvisoryBlocked).mockReturnValue(null);

vi.mock("@/hooks/useChatHistory");
vi.mock("@/lib/api", () => ({
  getSettings: async () => ({ chat_message_max_chars: 20000 }),
  forkChatSession: vi.fn(),
  truncateChatSession: vi.fn(),
  getChatSession: vi.fn(),
}));
vi.mock("react-router-dom", () => ({
  useNavigate: () => mockNavigate,
  useInRouterContext: () => false,
}));
vi.mock("sonner", () => ({
  toast: {
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
  },
}));
vi.mock("./MessageBubble", () => ({
  MessageBubble: ({ message, onFork, userInitial }: { message: { id: string; role: string; content: string }; onFork?: () => void; userInitial?: string }) => (
    <div data-testid="message-bubble" data-message-id={message.id} data-user-initial={userInitial}>
      {message.content}
      {onFork && <button type="button" aria-label={`Fork ${message.id}`} onClick={onFork}>Fork</button>}
    </div>
  ),
}));
vi.mock("./AssistantMessage", () => ({
  AssistantMessage: ({ message, onRetry, onFork }: { message: { id: string; role: string; content: string }; onRetry?: () => void; onFork?: () => void }) => (
    <div data-testid="message-bubble" data-message-id={message.id}>
      {message.content}
      {onRetry && <button type="button" aria-label={`Retry ${message.id}`} onClick={onRetry}>Retry</button>}
      {onFork && <button type="button" aria-label={`Fork ${message.id}`} onClick={onFork}>Fork</button>}
    </div>
  ),
}));

// Mock framer-motion to avoid animation issues in tests
vi.mock("framer-motion", () => ({
  motion: {
    div: ({ children, ...props }: { children: React.ReactNode }) => (
      <div data-testid="motion-div" {...props}>{children}</div>
    ),
  },
  AnimatePresence: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useReducedMotion: () => false,
}));

// Mock @tanstack/react-virtual
// Track message count dynamically for virtualizer mock
let _mockMessageCount = 0;
const _createVirtualItems = () =>
  Array.from({ length: _mockMessageCount }, (_, i) => ({
    index: i,
    start: i * 120,
    size: 120,
    key: `mock-msg-${i}`,
  }));

vi.mock("@tanstack/react-virtual", () => ({
  useVirtualizer: vi.fn(() => ({
    getVirtualItems: () => _createVirtualItems(),
    getTotalSize: () => _mockMessageCount * 120,
    measureElement: vi.fn((el) => ({
      getBoundingClientRect: () => ({ height: 120 }),
    })),
    scrollToIndex: vi.fn(),
    measure: vi.fn(),
  })),
}));

import { useSendMessage, MAX_INPUT_LENGTH } from "@/hooks/useSendMessage";
import { useChatHistory } from "@/hooks/useChatHistory";
import { truncateChatSession, forkChatSession } from "@/lib/api";
import { toast } from "sonner";
import { TooltipProvider } from "@/components/ui/tooltip";

// Helper to render Composer with required providers
const renderComposerWithProviders = (props: React.ComponentProps<typeof Composer>) => {
  return render(
    <TooltipProvider>
      <Composer {...props} />
    </TooltipProvider>
  );
};

// Helper to set messages in both normalized fields and keep _mockMessageCount in sync
function setMockMessages(messages: Array<{ id: string; role: string; content: string; [key: string]: any }>) {
  mockChatState.messageIds = messages.map((m) => m.id);
  mockChatState.messagesById = Object.fromEntries(messages.map((m) => [m.id, m]));
}

describe("TranscriptPane", () => {
  const mockSetInput = vi.fn();
  const mockHandleSend = vi.fn();
  const mockHandleStop = vi.fn();
  const mockSendDirect = vi.fn();
  const mockRefreshHistory = vi.fn();
  const mockGetActiveVault = vi.fn();
  beforeEach(() => {
    vi.clearAllMocks();
    (useChatStore as unknown as { getState: ReturnType<typeof vi.fn> }).getState = vi.fn(() => mockChatState);
    // The retry revision raises the streaming flag through setState
    // (issue #991 review PRR-003(b)); stub it like getState.
    (useChatStore as unknown as {
      setState: (partial: Partial<typeof mockChatState>) => void;
    }).setState = (partial) => {
      Object.assign(mockChatState, partial);
    };

    // Reset shared mock state
    mockChatState.messageIds = [];
    mockChatState.messagesById = {};
    mockChatState.input = "";
    mockChatState.isStreaming = false;
    mockChatState.streamingMessageId = null;
    mockChatState.inputError = null;
    mockChatState.setInput = mockSetInput;
    mockChatState.setIsStreaming = vi.fn();
    mockChatState.setAbortFn = vi.fn();
    mockChatState.setInputError = vi.fn();
    mockChatState.addMessage = vi.fn();
    mockChatState.updateMessage = vi.fn();
    mockChatState.removeMessagesFrom = vi.fn();
    mockChatState.stopStreaming = vi.fn();
    mockChatState.loadChat = vi.fn();
    mockChatState.newChat = vi.fn();
    mockAuthState.user = null;

    // Mock useVaultStore with selector support
    (useVaultStore as unknown as ReturnType<typeof vi.fn>).mockImplementation((selector) => {
      const state = {
        vaults: [
          { id: 1, name: "Test Vault", file_count: 5, indexed_file_count: 5 },
        ],
        activeVaultId: 1,
        getActiveVault: mockGetActiveVault,
      };
      return selector ? selector(state) : state;
    });

    (useSendMessage as ReturnType<typeof vi.fn>).mockReturnValue({
      handleSend: mockHandleSend,
      handleStop: mockHandleStop,
      // The retry continuation calls sendDirect after the truncate resolves;
      // leaving it undefined made the continuation throw post-teardown (CI
      // Frontend failure on the F-001 pin test).
      sendDirect: mockSendDirect,
    });

    (useChatHistory as ReturnType<typeof vi.fn>).mockReturnValue({
      refreshHistory: mockRefreshHistory,
      chatHistory: [],
      isChatLoading: false,
      chatHistoryError: null,
    });

    mockGetActiveVault.mockReturnValue({
      id: 1,
      name: "Test Vault",
      file_count: 5,
      indexed_file_count: 5,
    });
  });

  describe("1. TranscriptPane renders EmptyTranscript when no messages", () => {
    it("shows EmptyTranscript component when messages array is empty", () => {
      render(<TranscriptPane />);
      expect(screen.getByText("What would you like to know?")).toBeInTheDocument();
    });

    it("does not render any MessageBubble when messages are empty", () => {
      render(<TranscriptPane />);
      expect(screen.queryByTestId("message-bubble")).not.toBeInTheDocument();
    });
  });

  describe("2. TranscriptPane renders message list when messages exist", () => {
    it("renders MessageBubble components for each message", () => {
      _mockMessageCount = 2;
      setMockMessages([
        { id: "1", role: "user", content: "Hello" },
        { id: "2", role: "assistant", content: "Hi there!" },
      ]);

      render(<TranscriptPane />);
      expect(screen.getAllByTestId("message-bubble")).toHaveLength(2);
    });

    it("renders user message correctly", () => {
      _mockMessageCount = 1;
      setMockMessages([{ id: "1", role: "user", content: "Test message" }]);

      render(<TranscriptPane />);
      expect(screen.getByText("Test message")).toBeInTheDocument();
    });

    it.each([
      [{ full_name: "Brett Example", username: "ignored" }, "B"],
      [{ full_name: "", username: "codex-user" }, "C"],
      [null, "U"],
    ])("derives the user avatar initial from the current auth user", (user, expectedInitial) => {
      mockAuthState.user = user;
      _mockMessageCount = 1;
      setMockMessages([{ id: "1", role: "user", content: "Initial source" }]);

      render(<TranscriptPane />);

      expect(screen.getByTestId("message-bubble")).toHaveAttribute("data-user-initial", expectedInitial);
    });

    it("guards fork requests against duplicate clicks while pending", async () => {
      let resolveFork!: (value: Awaited<ReturnType<typeof forkChatSession>>) => void;
      const forkPromise = new Promise<Awaited<ReturnType<typeof forkChatSession>>>((resolve) => {
        resolveFork = resolve;
      });
      vi.mocked(forkChatSession).mockReturnValue(forkPromise);
      mockChatState.activeChatId = "10";
      _mockMessageCount = 2;
      setMockMessages([
        { id: "m1", role: "user", content: "Question", seq: 1 },
        { id: "m2", role: "assistant", content: "Answer", seq: 2 },
      ]);

      render(<TranscriptPane />);

      await userEvent.dblClick(screen.getByLabelText("Fork m2"));

      expect(forkChatSession).toHaveBeenCalledTimes(1);
      // Issue #684: the fork anchors on the highest durable seq up to and
      // including the clicked message, not the local positional index.
      expect(forkChatSession).toHaveBeenCalledWith(10, { through_seq: 2 });
      await waitFor(() => expect(screen.queryByLabelText("Fork m2")).not.toBeInTheDocument());

      resolveFork({
        id: 20,
        vault_id: 1,
        title: "Branch of Original",
        created_at: "2026-05-12T00:00:00Z",
        updated_at: "2026-05-12T00:00:00Z",
        forked_from_session_id: 10,
        fork_message_index: 1,
        messages: [
          {
            id: 101,
            role: "user",
            content: "Question",
            sources: null,
            created_at: "2026-05-12T00:00:00Z",
          },
          {
            id: 102,
            role: "assistant",
            content: "Answer",
            sources: null,
            wiki_refs: [{ wiki_label: "W1", title: "Runbook" }],
            created_at: "2026-05-12T00:00:00Z",
          },
        ],
      });

      await waitFor(() => expect(mockChatState.loadChat).toHaveBeenCalledTimes(1));
      // Issue #1153 AC5: the fork's stored vault scope (vault_id from the
      // fork response) rides as the third loadChat argument.
      expect(mockChatState.loadChat).toHaveBeenCalledWith(
        "20",
        expect.arrayContaining([
          expect.objectContaining({
            id: "102",
            wikiRefs: [{ wiki_label: "W1", title: "Runbook" }],
          }),
        ]),
        1
      );
      expect(mockRefreshHistory).toHaveBeenCalledTimes(1);
      expect(mockNavigate).toHaveBeenCalledWith("/chat/20");
    });

    it("retry pins the full truncate precondition triple: keep_seq AND observed tail (issue #684 review F-001)", async () => {
      // The third argument is the AC1 stale-view precondition's delivery
      // mechanism: it is an OPTIONAL API parameter, so tsc/eslint stay silent
      // if a regression drops it, and every other suite pins only the first
      // two arguments (call-count or slice). This exact 3-arg pin is the one
      // place a dropped or zeroed observed tail fails the suite. The id is
      // the ABA-proof half: per-session seqs are reused after a resave, the
      // tail row's PRIMARY KEY is not.
      vi.mocked(truncateChatSession).mockResolvedValue({
        remaining_count: 2,
        tail_seq: 2,
      });
      mockChatState.activeChatId = "10";
      _mockMessageCount = 4;
      setMockMessages([
        { id: "1", role: "user", content: "first question", seq: 1 },
        { id: "2", role: "assistant", content: "first answer", seq: 2 },
        { id: "3", role: "user", content: "second question", seq: 3 },
        { id: "4", role: "assistant", content: "second answer", seq: 4 },
      ]);

      render(<TranscriptPane />);

      await userEvent.click(screen.getByLabelText("Retry 4"));

      await waitFor(() => expect(truncateChatSession).toHaveBeenCalledTimes(1));
      // keep_seq = highest durable seq among kept rows (m1/m2) = 2;
      // expected tail = the client's observed tail row: seq 4, server id 4.
      expect(truncateChatSession).toHaveBeenCalledWith(10, 2, { seq: 4, id: 4 });
      // Drain the post-truncate continuation (removeMessagesFrom + sendDirect)
      // inside the test so it cannot throw after teardown.
      await waitFor(() => expect(mockSendDirect).toHaveBeenCalledTimes(1));
    });

    it("does not load the transcript when the fork response has no messages (issue #83)", async () => {
      vi.mocked(forkChatSession).mockResolvedValue({
        id: 99,
        vault_id: 1,
        title: "Empty Branch",
        created_at: "2026-05-15T00:00:00Z",
        updated_at: "2026-05-15T00:00:00Z",
        forked_from_session_id: 10,
        fork_message_index: 1,
        messages: [],
      });
      mockChatState.activeChatId = "10";
      _mockMessageCount = 2;
      setMockMessages([
        { id: "m1", role: "user", content: "Question", seq: 1 },
        { id: "m2", role: "assistant", content: "Answer", seq: 2 },
      ]);

      render(<TranscriptPane />);

      await userEvent.click(screen.getByLabelText("Fork m2"));

      await waitFor(() => expect(forkChatSession).toHaveBeenCalledTimes(1));
      await waitFor(() =>
        expect(toast.warning).toHaveBeenCalledWith(
          expect.stringMatching(/no messages/i)
        )
      );
      expect(mockChatState.loadChat).not.toHaveBeenCalled();
      expect(mockRefreshHistory).not.toHaveBeenCalled();
      expect(mockNavigate).not.toHaveBeenCalled();
    });
  });

  describe("jump to answer (message-anchored evidence jump)", () => {
    let scrollIntoViewTargets: Element[];
    beforeEach(() => {
      scrollIntoViewTargets = [];
      Element.prototype.scrollIntoView = vi.fn(function (this: Element) {
        scrollIntoViewTargets.push(this);
      });
    });

    const SHARED_SOURCE = { id: "shared-src", filename: "shared.pdf", source_label: "S1" };
    const OTHER_SOURCE = { id: "other-src", filename: "other.pdf", source_label: "S1" };

    const setTwoAnswersSharingOneSource = () => {
      _mockMessageCount = 2;
      setMockMessages([
        {
          id: "m1",
          role: "assistant",
          content: "First answer cites the source.",
          sources: [SHARED_SOURCE],
        },
        {
          id: "m2",
          role: "assistant",
          content: "Second answer cites the same source again.",
          sources: [SHARED_SOURCE],
        },
      ]);
    };

    // The transcript row wrapper rendered by TranscriptPane carries
    // data-message-id; its first child is the MessageRow ring div.
    const ringFor = (msgId: string): HTMLElement => {
      const wrappers = document.querySelectorAll(`[data-message-id="${msgId}"]`);
      expect(wrappers.length).toBeGreaterThan(0);
      return wrappers[0].firstElementChild as HTMLElement;
    };

    it("highlights the LATER message when the jump carries its messageId", () => {
      setTwoAnswersSharingOneSource();
      render(<TranscriptPane />);

      act(() => {
        window.dispatchEvent(
          new CustomEvent("evidence:jump-to-answer", {
            detail: { sourceId: "shared-src", messageId: "m2" },
          })
        );
      });

      expect(ringFor("m2")).toHaveClass("ring-2");
      expect(ringFor("m1")).not.toHaveClass("ring-2");
      expect(scrollIntoViewTargets).toHaveLength(1);
      expect(scrollIntoViewTargets[0].getAttribute("data-message-id")).toBe("m2");
    });

    it("falls back to legacy first-match when no messageId is dispatched", () => {
      // Persisted/forked selections have no message anchor — the jump must
      // still resolve to the first message citing the source.
      setTwoAnswersSharingOneSource();
      render(<TranscriptPane />);

      act(() => {
        window.dispatchEvent(
          new CustomEvent("evidence:jump-to-answer", {
            detail: { sourceId: "shared-src" },
          })
        );
      });

      expect(ringFor("m1")).toHaveClass("ring-2");
      expect(ringFor("m2")).not.toHaveClass("ring-2");
      expect(scrollIntoViewTargets[0].getAttribute("data-message-id")).toBe("m1");
    });

    it("falls back to first-match when the anchored message exists but does not cite the source", () => {
      _mockMessageCount = 3;
      setMockMessages([
        { id: "m1", role: "assistant", content: "First answer.", sources: [SHARED_SOURCE] },
        { id: "m2", role: "assistant", content: "Second answer.", sources: [SHARED_SOURCE] },
        { id: "m3", role: "assistant", content: "Unrelated answer.", sources: [OTHER_SOURCE] },
      ]);
      render(<TranscriptPane />);

      act(() => {
        window.dispatchEvent(
          new CustomEvent("evidence:jump-to-answer", {
            detail: { sourceId: "shared-src", messageId: "m3" },
          })
        );
      });

      expect(ringFor("m1")).toHaveClass("ring-2");
      expect(scrollIntoViewTargets[0].getAttribute("data-message-id")).toBe("m1");
    });
  });

  describe("3. Scroll-to-bottom button appears when scrolled up", () => {
    it("TranscriptPane has scroll area element", () => {
      render(<TranscriptPane />);
      expect(screen.getByRole("log")).toBeInTheDocument();
    });

    it("shows scroll button when TranscriptPane renders", () => {
      render(<TranscriptPane />);
      // Verify the scroll area exists (actual scroll behavior is tested via integration)
      const scrollArea = screen.getByRole("log");
      expect(scrollArea).toBeInTheDocument();
    });
  });

  describe("4. Composer renders textarea with placeholder", () => {
    it("renders textarea with correct placeholder text", () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });
      expect(screen.getByPlaceholderText(/Message\.\.\..*Enter to send.*Shift\+Enter.*newline.*\/ for commands/i)).toBeInTheDocument();
    });

    it("textarea has correct aria-label", () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });
      expect(screen.getByLabelText("Message input")).toBeInTheDocument();
    });
  });

  describe("5. Composer shows VaultContextPill when vault is active", () => {
    it("displays vault badge with vault name", () => {
      mockGetActiveVault.mockReturnValue({
        id: 1,
        name: "Test Vault",
        file_count: 5,
      });

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });
      expect(screen.getByText("Test Vault")).toBeInTheDocument();
    });

    it("vault pill has correct aria-label", () => {
      mockGetActiveVault.mockReturnValue({
        id: 1,
        name: "Test Vault",
        file_count: 5,
      });

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });
      expect(screen.getByLabelText("Active vault: Test Vault")).toBeInTheDocument();
    });
  });

  describe("6. Composer hides VaultContextPill when no vault", () => {
    it("does not render vault badge when no active vault", () => {
      // F-2: production derives the active vault from vaults+activeVaultId;
      // model "no active vault" the way the store now represents it.
      (useVaultStore as unknown as ReturnType<typeof vi.fn>).mockImplementation((selector) => {
        const state = {
          vaults: [{ id: 1, name: "Test Vault", file_count: 5 }],
          activeVaultId: null,
        };
        return selector ? selector(state) : state;
      });

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });
      expect(screen.queryByLabelText(/Active vault:/i)).not.toBeInTheDocument();
    });

    it("does not show vault name in badge when no vault is active", () => {
      // F-2: same derivation — no active vault means no badge text.
      (useVaultStore as unknown as ReturnType<typeof vi.fn>).mockImplementation((selector) => {
        const state = {
          vaults: [{ id: 1, name: "Test Vault", file_count: 5 }],
          activeVaultId: null,
        };
        return selector ? selector(state) : state;
      });

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });
      expect(screen.queryByText("Test Vault")).not.toBeInTheDocument();
    });
  });

  describe("7. Composer slash menu opens when \"/\" is typed", () => {
    it("shows slash command menu when user types /", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      await act(async () => {
        await userEvent.click(textarea);
        await userEvent.type(textarea, "/");
      });

      await waitFor(() => {
        expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeInTheDocument();
      });
    });

    it("slash menu contains all 4 commands by default", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      await act(async () => {
        await userEvent.click(textarea);
        await userEvent.type(textarea, "/");
      });

      await waitFor(() => {
        const listbox = screen.getByRole("listbox", { name: "Slash commands" });
        expect(within(listbox).getByText("/summarize")).toBeInTheDocument();
        expect(within(listbox).getByText("/compare")).toBeInTheDocument();
        expect(within(listbox).getByText("/timeline")).toBeInTheDocument();
        expect(within(listbox).getByText("/actions")).toBeInTheDocument();
      });
    });
  });

  describe("8. Composer slash menu filters commands", () => {
    it("shows no commands when filter matches nothing", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      await act(async () => {
        await userEvent.click(textarea);
        await userEvent.type(textarea, "/xyz");
      });

      // Menu should not be visible when no commands match
      expect(screen.queryByRole("listbox", { name: "Slash commands" })).not.toBeInTheDocument();
    });

    it("slash menu opens when / is typed", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      await act(async () => {
        await userEvent.click(textarea);
        await userEvent.type(textarea, "/");
      });

      await waitFor(() => {
        expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeInTheDocument();
      });
    });
  });

  describe("9. Composer Enter sends when menu is closed", () => {
    it("calls onSend when Enter is pressed without Shift and menu is closed", async () => {
      mockChatState.input = "Test message";

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      // Ensure menu is not open (type without leading /)
      await act(async () => {
        await userEvent.type(textarea, "Test message");
      });
      
      // Press Enter without Shift
      fireEvent.keyDown(textarea, { key: "Enter", shiftKey: false });

      await waitFor(() => {
        expect(mockHandleSend).toHaveBeenCalled();
      });
    });

    it("does not send if input is only whitespace", async () => {
      mockChatState.input = "   ";

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      fireEvent.keyDown(textarea, { key: "Enter", shiftKey: false });

      expect(mockHandleSend).not.toHaveBeenCalled();
    });
  });

  describe("10. Composer Enter selects menu item when menu is open", () => {
    it("inserts command and closes menu when Enter is pressed with menu open", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      await act(async () => {
        await userEvent.click(textarea);
        await userEvent.type(textarea, "/");
      });

      await waitFor(() => {
        expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeInTheDocument();
      });

      // Press Enter to select first command
      fireEvent.keyDown(textarea, { key: "Enter" });

      await waitFor(() => {
        expect(mockSetInput).toHaveBeenCalledWith("/summarize ");
      });
    });

    it("Escape key closes the menu", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      await act(async () => {
        await userEvent.click(textarea);
        await userEvent.type(textarea, "/");
      });

      await waitFor(() => {
        expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeInTheDocument();
      });

      fireEvent.keyDown(textarea, { key: "Escape" });

      expect(screen.queryByRole("listbox", { name: "Slash commands" })).not.toBeInTheDocument();
    });

    it("clicking a command in menu inserts it", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      await act(async () => {
        await userEvent.click(textarea);
        await userEvent.type(textarea, "/");
      });

      await waitFor(() => {
        expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeInTheDocument();
      });

      const compareCommand = screen.getByText("/compare");
      await act(async () => {
        await userEvent.click(compareCommand);
      });

      await waitFor(() => {
        expect(mockSetInput).toHaveBeenCalledWith("/compare ");
      });
    });
  });

  describe("11. Composer Shift+Enter adds newline", () => {
    it("does not call onSend when Shift+Enter is pressed", async () => {
      mockChatState.input = "Test";

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      fireEvent.keyDown(textarea, { key: "Enter", shiftKey: true });

      expect(mockHandleSend).not.toHaveBeenCalled();
    });

    it("textarea updates on key events for newline handling", async () => {
      mockChatState.input = "Line 1";

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      // Shift+Enter should be handled without sending
      fireEvent.keyDown(textarea, { key: "Enter", shiftKey: true });
      
      // Verify send was NOT called
      expect(mockHandleSend).not.toHaveBeenCalled();
    });
  });

  describe("12. Composer send button disabled when input is empty", () => {
    it("send button is disabled when input is empty", () => {
      mockChatState.input = "";

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const sendButton = screen.getByLabelText(/send message/i);
      expect(sendButton).toBeDisabled();
    });

    it("send button is disabled when input is only whitespace", () => {
      mockChatState.input = "   ";

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const sendButton = screen.getByLabelText(/send message/i);
      expect(sendButton).toBeDisabled();
    });

    it("send button is enabled when input has content", () => {
      mockChatState.input = "Hello";

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const sendButton = screen.getByLabelText(/send message/i);
      expect(sendButton).not.toBeDisabled();
    });
  });

  describe("12a. Composer clears slash menu on send button submit", () => {
    it("closes the slash menu when the send button submits a message", async () => {
      mockChatState.input = "/summarize this";
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);

      fireEvent.change(textarea, { target: { value: "/summarize" } });

      await waitFor(() => {
        expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeInTheDocument();
      });

      fireEvent.click(screen.getByRole("button", { name: "Send message" }));

      await waitFor(() => {
        expect(mockHandleSend).toHaveBeenCalled();
        expect(screen.queryByRole("listbox", { name: "Slash commands" })).not.toBeInTheDocument();
      });
    });
  });

  describe("13. Composer stop button visible during streaming", () => {
    it("shows stop button when isStreaming is true", () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: true });
      // AMEND (issue #1254, Design 9): Stop is icon-only with Send's footprint
      // (no visible "Stop" text); its accessible name is unchanged.
      expect(screen.queryByText("Stop")).not.toBeInTheDocument();
      expect(screen.getByLabelText("Stop generating")).toBeInTheDocument();
    });

    it("calls onStop when stop button is clicked", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: true });

      const stopButton = screen.getByLabelText("Stop generating");
      
      await act(async () => {
        await userEvent.click(stopButton);
      });

      expect(mockHandleStop).toHaveBeenCalled();
    });

    it("send button is hidden when streaming", () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: true });
      expect(screen.queryByLabelText(/send message/i)).not.toBeInTheDocument();
    });
  });

  describe("14. Composer attachment affordance", () => {
    it("renders an attachment button for file upload", () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      expect(screen.getByLabelText(/attach file/i)).toBeInTheDocument();
    });
  });

  describe("15. EmptyTranscript shows suggested prompts when vault has docs", () => {
    it("displays all 4 suggested prompts when hasIndexedDocs is true", () => {
      render(
        <EmptyTranscript
          onPromptClick={mockSetInput}
          hasIndexedDocs={true}
          onNavigateToDocuments={mockNavigate}
        />
      );

      expect(
        screen.getByText("Summarize the uploaded documents with citations")
      ).toBeInTheDocument();
      expect(
        screen.getByText("Find contradictions or conflicts across sources")
      ).toBeInTheDocument();
      expect(
        screen.getByText("Create an action-item list from the documents")
      ).toBeInTheDocument();
      expect(
        screen.getByText("Show the strongest evidence for the main conclusion")
      ).toBeInTheDocument();
    });

    it("displays appropriate heading for vault with docs", () => {
      render(
        <EmptyTranscript
          onPromptClick={mockSetInput}
          hasIndexedDocs={true}
          onNavigateToDocuments={mockNavigate}
        />
      );

      expect(screen.getByText("What would you like to know?")).toBeInTheDocument();
    });

    it("prompts list has correct role and aria-label", () => {
      render(
        <EmptyTranscript
          onPromptClick={mockSetInput}
          hasIndexedDocs={true}
          onNavigateToDocuments={mockNavigate}
        />
      );

      expect(screen.getByRole("list", { name: "Suggested prompts" })).toBeInTheDocument();
    });
  });

  describe("16. EmptyTranscript shows EmptyVaultCTA when vault has no docs", () => {
    it("displays empty vault heading", () => {
      render(
        <EmptyTranscript
          onPromptClick={mockSetInput}
          hasIndexedDocs={false}
          onNavigateToDocuments={mockNavigate}
        />
      );

      expect(screen.getByText("Upload documents to get started")).toBeInTheDocument();
    });

    it("displays empty vault description", () => {
      render(
        <EmptyTranscript
          onPromptClick={mockSetInput}
          hasIndexedDocs={false}
          onNavigateToDocuments={mockNavigate}
        />
      );

      expect(screen.getByText(/Add documents to your vault/i)).toBeInTheDocument();
    });

    it("shows 'Go to Documents' button", () => {
      render(
        <EmptyTranscript
          onPromptClick={mockSetInput}
          hasIndexedDocs={false}
          onNavigateToDocuments={mockNavigate}
        />
      );

      expect(screen.getByText("Go to Documents")).toBeInTheDocument();
    });

    it("does not show suggested prompts when hasIndexedDocs is false", () => {
      render(
        <EmptyTranscript
          onPromptClick={mockSetInput}
          hasIndexedDocs={false}
          onNavigateToDocuments={mockNavigate}
        />
      );

      expect(
        screen.queryByText("Summarize the uploaded documents with citations")
      ).not.toBeInTheDocument();
      expect(screen.queryByRole("list", { name: "Suggested prompts" })).not.toBeInTheDocument();
    });
  });

  describe("17. Clicking suggested prompt sets input in store", () => {
    it("calls onPromptClick with correct prompt when clicked", async () => {
      render(
        <EmptyTranscript
          onPromptClick={mockSetInput}
          hasIndexedDocs={true}
          onNavigateToDocuments={mockNavigate}
        />
      );

      const promptText = "Summarize the uploaded documents with citations";
      const promptButton = screen.getByText(promptText);

      await act(async () => {
        await userEvent.click(promptButton);
      });

      expect(mockSetInput).toHaveBeenCalledWith(promptText);
    });

    it("works for all suggested prompts", async () => {
      render(
        <EmptyTranscript
          onPromptClick={mockSetInput}
          hasIndexedDocs={true}
          onNavigateToDocuments={mockNavigate}
        />
      );

      const prompts = [
        "Summarize the uploaded documents with citations",
        "Find contradictions or conflicts across sources",
        "Create an action-item list from the documents",
        "Show the strongest evidence for the main conclusion",
      ];

      for (const prompt of prompts) {
        vi.clearAllMocks();
        const button = screen.getByText(prompt);
        await act(async () => {
          await userEvent.click(button);
        });
        expect(mockSetInput).toHaveBeenCalledWith(prompt);
      }
    });
  });

  describe("Additional coverage", () => {
    it("textarea is readOnly (not disabled) when streaming so users can still scroll their draft", () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: true });

      const textarea = screen.getByLabelText("Message input");
      expect(textarea).toHaveAttribute("readonly");
      expect(textarea).not.toBeDisabled();
    });

    it("shows error message when inputError is set", () => {
      mockChatState.inputError = "Test error message";

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      expect(screen.getByRole("alert")).toHaveTextContent("Test error message");
    });

    it("character count shows warning when input is near max length", () => {
      // Issue #991: the counter tracks the effective cap (20_000 in this
      // suite's hook mock); 15,001 > 75% of it → counter renders without
      // the destructive class.
      const longInput = "a".repeat(15_001);
      mockChatState.input = longInput;

      const { rerender } = renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const charCount = screen.getByText(/15001\/20000/);
      expect(charCount).toBeInTheDocument();
      expect(charCount).not.toHaveClass(/destructive/);

      // Below the 75% trigger the counter stays hidden.
      mockChatState.input = "a".repeat(1_700);
      rerender(
        <TooltipProvider>
          <Composer onSend={mockHandleSend} onStop={mockHandleStop} isStreaming={false} />
        </TooltipProvider>
      );
      expect(screen.queryByText(/\d+\/20000/)).not.toBeInTheDocument();
    });

    it("character count shows destructive color when over max", () => {
      // Issue #991: 20,001 > the effective 20,000 cap (this suite's hook
      // mock) → counter renders with the destructive class.
      const overMaxInput = "a".repeat(20_001);
      mockChatState.input = overMaxInput;

      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const charCount = screen.getByText(/20001\/20000/);
      expect(charCount).toHaveClass(/destructive/);
    });

    it("keyboard navigation works in slash menu", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      await act(async () => {
        await userEvent.click(textarea);
        await userEvent.type(textarea, "/");
      });

      await waitFor(() => {
        expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeInTheDocument();
      });

      // Navigate down
      fireEvent.keyDown(textarea, { key: "ArrowDown" });
      
      // Verify menu still visible after navigation
      await waitFor(() => {
        expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeInTheDocument();
      });
    });

    it("slash hint button exists", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const slashButton = screen.getByLabelText("Open slash commands");
      expect(slashButton).toBeInTheDocument();
    });

    it("TranscriptPane renders with empty vault CTA", () => {
      // F-2: an active vault with zero indexed docs drives the CTA via the
      // vaults+activeVaultId derivation now.
      (useVaultStore as unknown as ReturnType<typeof vi.fn>).mockImplementation((selector) => {
        const state = {
          vaults: [{ id: 1, name: "Empty Vault", file_count: 0 }],
          activeVaultId: 1,
        };
        return selector ? selector(state) : state;
      });

      render(<TranscriptPane />);

      expect(screen.getByText("Upload documents to get started")).toBeInTheDocument();
    });

    it("handles multiline input", async () => {
      renderComposerWithProviders({ onSend: mockHandleSend, onStop: mockHandleStop, isStreaming: false });

      const textarea = screen.getByPlaceholderText(/Message\.\.\./i);
      
      // Type text and then newline
      await act(async () => {
        await userEvent.type(textarea, "Hello world");
      });

      expect(mockSetInput).toHaveBeenCalled();
    });

    it("shows MAX_INPUT_LENGTH constant is 100000", () => {
      expect(MAX_INPUT_LENGTH).toBe(100_000);
    });
  });
});
