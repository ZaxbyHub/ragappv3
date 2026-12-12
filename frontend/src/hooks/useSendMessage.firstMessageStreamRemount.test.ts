// frontend/src/hooks/useSendMessage.firstMessageStreamRemount.test.ts
// Regression: the first message of a new chat appeared as one block at the
// end instead of streaming. sendCore calls onSessionCreated (which navigates
// to /chat/:id) BEFORE chatStream; PageShell keys page content by pathname,
// so ChatShell and the sending hook instance REMOUNT mid-turn. The stream's
// callbacks belong to the unmounted instance, and its per-instance
// coalescing hook's flush/rAF early-returned once unmounted, so the store row
// never advanced until onComplete. The coalescer must live in the turn
// closure (store sync independent of React mount state).

import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSendMessage } from "./useSendMessage";
import { useChatStore } from "@/stores/useChatStore";
import { useChatModeStore } from "@/stores/useChatModeStore";
import { useLlmHealthStore } from "@/stores/useLlmHealthStore";
import { useChatShellStore } from "@/stores/useChatShellStore";

class MockResizeObserver {
  observe = vi.fn();
  unobserve = vi.fn();
  disconnect = vi.fn();
}
global.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;

interface StreamHandlers {
  onMessage: (chunk: string) => void;
  onFinalContent: (content: string) => void;
  onComplete: () => Promise<void>;
  onError: (error: Error) => void;
}

const apiMocks = vi.hoisted(() => ({
  createChatSession: vi.fn(),
  chatStream: vi.fn(),
  addChatMessagesBatch: vi.fn(),
}));
const refreshHistoryMock = vi.hoisted(() => vi.fn(async () => {}));

vi.mock("@/lib/api", () => ({
  getSettings: async () => ({ chat_message_max_chars: 20000 }),
  createChatSession: (...args: unknown[]) => apiMocks.createChatSession(...args),
  addChatMessagesBatch: (...args: unknown[]) => apiMocks.addChatMessagesBatch(...args),
  addChatMessagesBatchKeepalive: vi.fn(),
  chatStream: (...args: unknown[]) => apiMocks.chatStream(...args),
}));

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

function resetStores(): void {
  useChatStore.setState({
    messageIds: [],
    messagesById: {},
    streamingMessageId: null,
    input: "",
    isStreaming: false,
    abortFn: null,
    inputError: null,
    expandedSources: new Set(),
    activeChatId: null,
    activeSessionVaultId: null,
    pendingTurnPersist: null,
    messageEditVersions: {},
    activeEditVersion: {},
  });
  useLlmHealthStore.setState({ thinking: true, instant: true });
  useChatModeStore.setState({ scopeDocumentIds: null });
  useChatShellStore.setState({ sessionListRefreshToken: 0 });
}

// Deterministic rAF: callbacks run only when the test advances a frame.
let frameQueue: Map<number, FrameRequestCallback>;
let nextFrameId: number;
function runFrame(): void {
  const pending = [...frameQueue.values()];
  frameQueue.clear();
  for (const cb of pending) cb(0);
}

function assistantContent(): string | undefined {
  const state = useChatStore.getState();
  return state.messageIds
    .map((id) => state.messagesById[id])
    .find((m) => m?.role === "assistant")?.content;
}

describe("useSendMessage first-message streaming across a remount", () => {
  let handlers: StreamHandlers | null;
  let contentWrites: string[];
  let unsubscribe: () => void;
  let first: ReturnType<typeof renderHook<ReturnType<typeof useSendMessage>, unknown>> | undefined;
  let second: ReturnType<typeof renderHook<ReturnType<typeof useSendMessage>, unknown>> | undefined;

  async function startFirstMessageAndRemount(): Promise<void> {
    const instance = renderHook(() =>
      useSendMessage(7, refreshHistoryMock, {
        // Mirrors handleSessionCreated -> navigate(): the page remounts.
        onSessionCreated: () => {
          instance.unmount();
          first = undefined;
          second = renderHook(() => useSendMessage(7, refreshHistoryMock));
        },
      })
    );
    first = instance;
    useChatStore.setState({ input: "first question" });
    await act(async () => {
      void instance.result.current.handleSend();
    });
    await waitFor(() => {
      expect(handlers).not.toBeNull();
    });
  }

  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(console, "error").mockImplementation(() => {});
    resetStores();
    handlers = null;
    first = undefined;
    second = undefined;
    contentWrites = [];
    frameQueue = new Map();
    nextFrameId = 1;
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
      const id = nextFrameId++;
      frameQueue.set(id, cb);
      return id;
    });
    vi.stubGlobal("cancelAnimationFrame", (id: number) => {
      frameQueue.delete(id);
    });

    apiMocks.createChatSession.mockResolvedValue({ id: 12 });
    apiMocks.addChatMessagesBatch.mockResolvedValue([
      { id: 100, created_at: "2026-05-12T00:00:00Z", seq: 1 },
      { id: 101, created_at: "2026-05-12T00:00:01Z", seq: 2 },
    ]);
    apiMocks.chatStream.mockImplementation((_m: unknown, h: StreamHandlers) => {
      handlers = h;
      return vi.fn();
    });

    let last: string | undefined;
    unsubscribe = useChatStore.subscribe(() => {
      const c = assistantContent();
      if (c !== last) {
        last = c;
        if (c) contentWrites.push(c);
      }
    });
  });

  afterEach(() => {
    unsubscribe();
    first?.unmount();
    second?.unmount();
    // The turn-scoped coalescer is deliberately not tied to React mount
    // state, so drop any frame a test left pending rather than let it fire
    // into a later test's store.
    frameQueue.clear();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("streams into the store after the sending instance unmounted, coalesced per frame", async () => {
    await startFirstMessageAndRemount();

    await act(async () => {
      handlers!.onMessage("Hello");
      handlers!.onMessage(", ");
      handlers!.onMessage("world");
    });
    // Nothing is written before the frame (UI-PERF-2 coalescing).
    expect(contentWrites).toEqual([]);

    await act(async () => {
      runFrame();
    });
    // One write carrying all three chunks, before onComplete.
    expect(assistantContent()).toBe("Hello, world");
    expect(contentWrites).toEqual(["Hello, world"]);

    await act(async () => {
      handlers!.onMessage("!");
      runFrame();
    });
    expect(assistantContent()).toBe("Hello, world!");
    expect(contentWrites).toEqual(["Hello, world", "Hello, world!"]);
  });

  it("a pending frame after onFinalContent does not clobber the repaired content", async () => {
    await startFirstMessageAndRemount();

    await act(async () => {
      handlers!.onMessage("dirty [S9] text");
      handlers!.onFinalContent("clean text");
    });
    await act(async () => {
      runFrame();
    });
    expect(assistantContent()).toBe("clean text");

    await act(async () => {
      await handlers!.onComplete();
    });
    expect(assistantContent()).toBe("clean text");
  });

  it("a chunk and frame arriving after onFinalContent do not overwrite the repaired content", async () => {
    await startFirstMessageAndRemount();

    await act(async () => {
      handlers!.onMessage("dirty [S9] text");
      handlers!.onFinalContent("clean text");
      handlers!.onMessage(" late chunk");
    });
    await act(async () => {
      runFrame();
    });
    expect(assistantContent()).toBe("clean text");

    // The persisted turn must match what is shown, not the late chunk.
    await act(async () => {
      await handlers!.onComplete();
    });
    await waitFor(() => {
      expect(apiMocks.addChatMessagesBatch).toHaveBeenCalled();
    });
    const payload = apiMocks.addChatMessagesBatch.mock.calls.at(-1)?.[1] as Array<
      Record<string, unknown>
    >;
    expect(payload.find((m) => m.role === "assistant")?.content).toBe("clean text");
  });

  it("falls back to one 50ms timer write when requestAnimationFrame is unavailable", async () => {
    await startFirstMessageAndRemount();
    // Fake timers first: useFakeTimers installs its own requestAnimationFrame,
    // so the "unavailable" stub must go on after it.
    vi.useFakeTimers();
    vi.stubGlobal("requestAnimationFrame", undefined);

    act(() => {
      handlers!.onMessage("Hello");
      handlers!.onMessage(", world");
    });
    act(() => {
      vi.advanceTimersByTime(49);
    });
    expect(contentWrites).toEqual([]);

    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(contentWrites).toEqual(["Hello, world"]);
  });

  it("onComplete writes the un-flushed tail synchronously", async () => {
    await startFirstMessageAndRemount();

    await act(async () => {
      handlers!.onMessage("tail not yet flushed");
      await handlers!.onComplete();
    });
    expect(assistantContent()).toBe("tail not yet flushed");
  });

  it("onError writes the un-flushed tail synchronously", async () => {
    await startFirstMessageAndRemount();

    act(() => {
      handlers!.onMessage("partial before failure");
      handlers!.onError(new Error("stream failed"));
    });
    // No frame has run: only the onError drain can have written this.
    expect(frameQueue.size).toBe(0);
    expect(assistantContent()).toBe("partial before failure");

    // Let the failed-turn save settle inside this test; it persists the
    // partial answer from the turn's own copy.
    await waitFor(() => {
      expect(apiMocks.addChatMessagesBatch).toHaveBeenCalled();
    });
    const payload = apiMocks.addChatMessagesBatch.mock.calls.at(-1)?.[1] as Array<
      Record<string, unknown>
    >;
    expect(payload.find((m) => m.role === "assistant")?.content).toBe("partial before failure");
  });
});
