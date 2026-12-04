// frontend/src/hooks/useSendMessage.serverDefaultMode.test.ts
// Issue #1254 AC2 (A4-01): the send path resolves the default chat mode from
// the SERVER's saved `settings.default_chat_mode`, never from an unsaved
// Settings-form edit in `formData`.
//
// Mirrors the @/lib/api mock pattern of useSendMessage.m01.test.ts (same
// hoisted mocks and store reset so a send completes without throwing).

import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSendMessage } from "./useSendMessage";
import { useChatStore } from "@/stores/useChatStore";
import { useChatModeStore } from "@/stores/useChatModeStore";
import { useChatShellStore } from "@/stores/useChatShellStore";
import { useLlmHealthStore } from "@/stores/useLlmHealthStore";
import { useSettingsStore } from "@/stores/useSettingsStore";
import { useVaultStore } from "@/stores/useVaultStore";
import type { SettingsResponse, Vault } from "@/lib/api";

const apiMocks = vi.hoisted(() => ({
  createChatSession: vi.fn(),
  addChatMessage: vi.fn(),
  addChatMessagesBatch: vi.fn(),
  chatStream: vi.fn(),
  getLlmModeHealth: vi.fn(),
  getSettings: vi.fn(async () => ({ chat_message_max_chars: 20000 })),
}));

vi.mock("@/lib/api", () => ({
  getSettings: (...args: unknown[]) => apiMocks.getSettings(...(args as [])),
  createChatSession: (...args: unknown[]) => apiMocks.createChatSession(...args),
  addChatMessage: (...args: unknown[]) => apiMocks.addChatMessage(...args),
  addChatMessagesBatch: (...args: unknown[]) => apiMocks.addChatMessagesBatch(...args),
  chatStream: (...args: unknown[]) => apiMocks.chatStream(...args),
  getLlmModeHealth: (...args: unknown[]) => apiMocks.getLlmModeHealth(...args),
}));

function makeVault(id: number, name: string): Vault {
  return {
    id,
    name,
    description: "",
    created_at: "2026-09-01T00:00:00Z",
    updated_at: "2026-09-01T00:00:00Z",
    file_count: 1,
    memory_count: 0,
    session_count: 0,
    org_id: null,
    effective_enrichment_enabled: true,
    effective_multimodal_enabled: true,
  } as Vault;
}

describe("useSendMessage server default mode (issue #1254 AC2)", () => {
  const initialFormData = useSettingsStore.getState().formData;

  beforeEach(() => {
    vi.clearAllMocks();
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
      pendingTurnPersist: null,
    });
    useLlmHealthStore.setState({
      thinking: true,
      instant: true,
      lastCheckedAt: Date.now(),
      checkFailed: false,
    });
    useChatShellStore.setState({ sessionListRefreshToken: 0 });
    useChatModeStore.setState({ chatMode: null, scopeDocumentIds: null });
    useVaultStore.setState({
      vaults: [makeVault(1, "Vault")],
      activeVaultId: 1,
      loading: false,
      error: null,
    });
    apiMocks.createChatSession.mockResolvedValue({ id: 42 });
    apiMocks.addChatMessagesBatch.mockResolvedValue([
      { id: 100, created_at: "2026-05-12T00:00:00Z", seq: 1 },
      { id: 101, created_at: "2026-05-12T00:00:01Z", seq: 2 },
    ]);
    apiMocks.chatStream.mockImplementation(
      (
        _messages: unknown,
        handlers: {
          onMessage: (chunk: string) => void;
          onComplete: () => Promise<void>;
        }
      ) => {
        handlers.onMessage("hello");
        void handlers.onComplete();
        return vi.fn();
      }
    );
  });

  afterEach(() => {
    useSettingsStore.setState({ settings: null, formData: initialFormData });
  });

  it("sends the server default mode, not an unsaved Settings form edit", async () => {
    useSettingsStore.setState({
      settings: { default_chat_mode: "thinking" } as SettingsResponse,
      // An unsaved edit on the Settings form.
      formData: { ...initialFormData, default_chat_mode: "instant" },
    });
    useChatStore.setState({ input: "Which mode answers this?" });

    const refresh = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useSendMessage(1, refresh));
    await act(async () => {
      await result.current.handleSend();
    });

    expect(apiMocks.chatStream).toHaveBeenCalledTimes(1);
    // chatStream(messages, callbacks, vaultId, mode, ...)
    expect(apiMocks.chatStream.mock.calls[0][3]).toBe("thinking");
  });

  it("applies no health fallback while health has never been probed", async () => {
    // Issue #1254 Design 3: an unknown health state (lastCheckedAt === null)
    // is not "down", so the send path must not fall back from the default.
    // Stale "instant down" values must be ignored while unknown; a known
    // probe with these values would fall back to thinking.
    useLlmHealthStore.setState({
      thinking: true,
      instant: false,
      lastCheckedAt: null,
      checkFailed: false,
    });
    useSettingsStore.setState({
      settings: { default_chat_mode: "instant" } as SettingsResponse,
    });
    useChatStore.setState({ input: "Which mode answers this?" });

    const refresh = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useSendMessage(1, refresh));
    await act(async () => {
      await result.current.handleSend();
    });

    expect(apiMocks.chatStream).toHaveBeenCalledTimes(1);
    expect(apiMocks.chatStream.mock.calls[0][3]).toBe("instant");
  });

  // Review F-006 / L5-01 (PR #1263): once a probe has completed, a mode the
  // probe reports down falls back on the send path (the payload matches the
  // Composer highlight).
  it("falls back to thinking when health is known and instant is down", async () => {
    useLlmHealthStore.setState({
      thinking: true,
      instant: false,
      lastCheckedAt: Date.now(),
      checkFailed: false,
    });
    useSettingsStore.setState({
      settings: { default_chat_mode: "instant" } as SettingsResponse,
    });
    useChatStore.setState({ input: "Which mode answers this?" });

    const refresh = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useSendMessage(1, refresh));
    await act(async () => {
      await result.current.handleSend();
    });

    expect(apiMocks.chatStream).toHaveBeenCalledTimes(1);
    expect(apiMocks.chatStream.mock.calls[0][3]).toBe("thinking");
  });
});

