// Issue #1343: a pending clarification marker from the done event is stored
// on the assistant message, persisted with the turn, and echoed back on that
// history item with the next request. Harness mirrors useSendMessage.test.ts.
import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useSendMessage } from "./useSendMessage";
import * as useSendMessageModule from "./useSendMessage";
import { useChatStore } from "@/stores/useChatStore";
import { useChatModeStore } from "@/stores/useChatModeStore";
import { useChatShellStore } from "@/stores/useChatShellStore";
import { useLlmHealthStore } from "@/stores/useLlmHealthStore";
import type { AddMessageRequest, ChatClarification, ChatMessage } from "@/lib/api";
import type { Message } from "@/stores/useChatStore";

const apiMocks = vi.hoisted(() => ({
  createChatSession: vi.fn(),
  addChatMessage: vi.fn(),
  addChatMessagesBatch: vi.fn(),
  chatStream: vi.fn(),
  getChatSession: vi.fn(),
  getLlmModeHealth: vi.fn(),
  getSettings: vi.fn(async () => ({ chat_message_max_chars: 20000 })),
}));

vi.mock("@/lib/api", () => ({
  getSettings: (...args: unknown[]) => apiMocks.getSettings(...(args as [])),
  createChatSession: (...args: unknown[]) => apiMocks.createChatSession(...args),
  addChatMessage: (...args: unknown[]) => apiMocks.addChatMessage(...args),
  addChatMessagesBatch: (...args: unknown[]) => apiMocks.addChatMessagesBatch(...args),
  chatStream: (...args: unknown[]) => apiMocks.chatStream(...args),
  getChatSession: (...args: unknown[]) => apiMocks.getChatSession(...args),
  getLlmModeHealth: (...args: unknown[]) => apiMocks.getLlmModeHealth(...args),
}));

const MARKER: ChatClarification = {
  candidates: ["Alex Rowan", "Alex Moreno"],
  pending_question: "When did he approve the expense?",
  pending_question_hash: "abc123",
};

type Handlers = {
  onMessage: (chunk: string) => void;
  onError?: (error: Error) => void;
  onClarification?: (c: ChatClarification) => void;
  onComplete: () => Promise<void> | void;
};

describe("useSendMessage clarification marker (issue #1343)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (useSendMessageModule as { __resetChatInputCapForTests?: () => void })
      .__resetChatInputCapForTests?.();
    useChatStore.setState({
      messageIds: [],
      messagesById: {},
      streamingMessageId: null,
      input: "",
      isStreaming: false,
      abortFn: null,
      inputError: null,
      expandedSources: new Set(),
      activeChatId: "42",
      activeSessionVaultId: 7,
      pendingTurnPersist: null,
    });
    useLlmHealthStore.setState({ thinking: true, instant: true });
    useChatShellStore.setState({ sessionListRefreshToken: 0 });
    useChatModeStore.setState({ scopeDocumentIds: null });
    apiMocks.addChatMessagesBatch
      .mockResolvedValueOnce([
        { id: 100, created_at: "2026-12-14T00:00:00Z", seq: 1 },
        { id: 101, created_at: "2026-12-14T00:00:01Z", seq: 2 },
      ])
      .mockResolvedValueOnce([
        { id: 102, created_at: "2026-12-14T00:00:02Z", seq: 3 },
        { id: 103, created_at: "2026-12-14T00:00:03Z", seq: 4 },
      ]);
  });

  it("stores, persists and echoes the marker on the next request", async () => {
    // First turn: the done event carries a clarification marker.
    apiMocks.chatStream.mockImplementationOnce((_messages: unknown, handlers: Handlers) => {
      handlers.onMessage("Which person do you mean: Alex Rowan or Alex Moreno?");
      handlers.onClarification?.(MARKER);
      void handlers.onComplete();
      return vi.fn();
    });
    // Second turn: an ordinary answer.
    apiMocks.chatStream.mockImplementationOnce((_messages: unknown, handlers: Handlers) => {
      handlers.onMessage("Alex Rowan approved it on Monday.");
      void handlers.onComplete();
      return vi.fn();
    });
    const refreshHistory = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useSendMessage(7, refreshHistory));

    useChatStore.setState({ input: "When did he approve the expense?" });
    await act(async () => {
      await result.current.handleSend();
    });
    await waitFor(() => {
      expect(apiMocks.addChatMessagesBatch).toHaveBeenCalledTimes(1);
    });

    // Stored on the assistant message.
    await waitFor(() => {
      expect(useChatStore.getState().messagesById["101"]?.clarification).toEqual(MARKER);
    });

    // Persisted with the assistant row.
    const firstBatch = apiMocks.addChatMessagesBatch.mock.calls[0][1] as Array<{
      role: string;
      clarification?: ChatClarification;
    }>;
    expect(firstBatch.find((m) => m.role === "assistant")?.clarification).toEqual(MARKER);
    expect(firstBatch.find((m) => m.role === "user")?.clarification).toBeUndefined();

    await waitFor(() => {
      expect(useChatStore.getState().isStreaming).toBe(false);
    });

    // Next request: the assistant history item echoes the marker; the user
    // items carry none.
    useChatStore.setState({ input: "Alex Rowan" });
    await act(async () => {
      await result.current.handleSend();
    });
    expect(apiMocks.chatStream).toHaveBeenCalledTimes(2);
    const sent = apiMocks.chatStream.mock.calls[1][0] as ChatMessage[];
    expect(sent).toEqual([
      { role: "user", content: "When did he approve the expense?" },
      {
        role: "assistant",
        content: "Which person do you mean: Alex Rowan or Alex Moreno?",
        clarification: MARKER,
      },
      { role: "user", content: "Alex Rowan" },
    ]);

    // An ordinary answer persists no marker.
    await waitFor(() => {
      expect(apiMocks.addChatMessagesBatch).toHaveBeenCalledTimes(2);
    });
    const secondBatch = apiMocks.addChatMessagesBatch.mock.calls[1][1] as Array<{
      role: string;
      clarification?: ChatClarification;
    }>;
    expect(secondBatch.find((m) => m.role === "assistant")?.clarification).toBeUndefined();
  });

  it("echoes a marker loaded from history (reload path)", async () => {
    apiMocks.chatStream.mockImplementationOnce((_messages: unknown, handlers: Handlers) => {
      handlers.onMessage("Alex Moreno approved it.");
      void handlers.onComplete();
      return vi.fn();
    });
    // State as ChatShell leaves it after mapSessionMessage on a reload.
    useChatStore.setState({
      messageIds: ["10", "11"],
      messagesById: {
        "10": { id: "10", role: "user", content: "When did he approve it?" },
        "11": { id: "11", role: "assistant", content: "Which Alex?", clarification: MARKER },
      },
      input: "Alex Moreno",
    });
    const refreshHistory = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useSendMessage(7, refreshHistory));

    await act(async () => {
      await result.current.handleSend();
    });

    const sent = apiMocks.chatStream.mock.calls[0][0] as ChatMessage[];
    expect(sent[1]).toEqual({ role: "assistant", content: "Which Alex?", clarification: MARKER });
    expect(sent[0]).not.toHaveProperty("clarification");
  });

  it("echoes only the last history entry's marker", async () => {
    apiMocks.chatStream.mockImplementationOnce((_messages: unknown, handlers: Handlers) => {
      handlers.onMessage("Alex Moreno approved it.");
      void handlers.onComplete();
      return vi.fn();
    });
    const older: ChatClarification = { ...MARKER, pending_question: "When did he sign it?" };
    useChatStore.setState({
      messageIds: ["10", "11", "12", "13"],
      messagesById: {
        "10": { id: "10", role: "user", content: "When did he sign it?" },
        "11": { id: "11", role: "assistant", content: "Which Alex?", clarification: older },
        "12": { id: "12", role: "user", content: "When did he approve it?" },
        "13": { id: "13", role: "assistant", content: "Which Alex?", clarification: MARKER },
      },
      input: "Alex Moreno",
    });
    const { result } = renderHook(() => useSendMessage(7, vi.fn().mockResolvedValue(undefined)));

    await act(async () => {
      await result.current.handleSend();
    });

    const sent = apiMocks.chatStream.mock.calls[0][0] as ChatMessage[];
    expect(sent.map((m) => m.clarification)).toEqual([undefined, undefined, undefined, MARKER, undefined]);
  });

  const restoreRows: Message[] = [
    { id: "1", role: "user", content: "When did he approve the expense?" },
    { id: "2", role: "assistant", content: "Which Alex?", clarification: MARKER },
  ];

  function restorePayload(): AddMessageRequest[] {
    return apiMocks.addChatMessagesBatch.mock.calls[0][1] as AddMessageRequest[];
  }

  it("a dropped revision re-appends the turn with its marker", async () => {
    useChatStore.setState({ isStreaming: true });
    const { result } = renderHook(() => useSendMessage(7, vi.fn().mockResolvedValue(undefined)));

    await act(async () => {
      await result.current.sendDirect("replacement", [], { restoreRows });
    });

    expect(apiMocks.chatStream).not.toHaveBeenCalled();
    expect(restorePayload()).toEqual([
      { role: "user", content: "When did he approve the expense?" },
      { role: "assistant", content: "Which Alex?", clarification: MARKER },
    ]);
  });

  it("an admission-rejected revision restores the turn with its marker", async () => {
    apiMocks.chatStream.mockImplementationOnce((_messages: unknown, handlers: Handlers) => {
      const rejected = new Error("Chat capacity is saturated; retry shortly");
      (rejected as { code?: string }).code = "ADMISSION_REJECTED";
      handlers.onError?.(rejected);
      void handlers.onComplete();
      return vi.fn();
    });
    const { result } = renderHook(() => useSendMessage(7, vi.fn().mockResolvedValue(undefined)));

    await act(async () => {
      await result.current.sendDirect("replacement", [], { restoreRows });
    });

    await waitFor(() => {
      expect(apiMocks.addChatMessagesBatch).toHaveBeenCalledTimes(1);
    });
    expect(restorePayload()).toEqual([
      { role: "user", content: "When did he approve the expense?" },
      { role: "assistant", content: "Which Alex?", clarification: MARKER },
    ]);
  });
});
