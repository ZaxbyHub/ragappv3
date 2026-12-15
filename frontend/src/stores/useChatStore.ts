import { create } from "zustand";
import { useShallow } from "zustand/shallow";
import type { Source, UsedMemory, WikiReference, KMSReference, CitationEnforcement, ChatClarification } from "@/lib/api";
import type { MessagePart } from "@/lib/messageParts";

export interface Message {
  id: string;
  role: "user" | "assistant";
  content: string;
  /**
   * Typed message parts (issue #554): ordered text/reasoning/source parts.
   * The reasoning display reads through this model rather than another
   * ad-hoc field. Transient stream state — NOT persisted to the session
   * rows (no backend schema change); absent after a reload.
   */
  parts?: MessagePart[];
  sources?: Source[];
  /**
   * Retrieved-but-not-yet-cited evidence candidates delivered mid-stream by
   * the versioned evidence SSE event (issue #508). Present only while the
   * message is streaming — cleared at done/stop/error.
   */
  candidateSources?: Source[];
  /** Memories the assistant used while generating this message (structured, with [M#] labels). */
  memoriesUsed?: UsedMemory[];
  /** Wiki evidence cited as [W#] in this assistant message. */
  wikiRefs?: WikiReference[];
  /** KMS evidence cited as [K#] in this assistant message. */
  kmsRefs?: KMSReference[];
  /** Explicit backend signal that a published KMS article supported this answer. */
  publishedKmsInContext?: boolean;
  /** Chat mode used to generate this assistant message. */
  mode?: "instant" | "thinking";
  /** Citation confidence scores per citation label, from the done event. */
  citationConfidence?: Record<string, number>;
  /** Unverifiable claims flagged by the citation validator. */
  unverifiableClaims?: string[];
  /** Currency/supersession warnings from the done event (issue #510 AC-17). */
  currencyWarnings?: string[];
  /** Citation-mode enforcement outcome from the done event (issue #510 UI-004). */
  citationEnforcement?: CitationEnforcement;
  /**
   * Pending clarification marker from the done event (issue #1343): the
   * assistant asked which person was meant. Persisted with the turn and
   * echoed back on this history item with the next request.
   */
  clarification?: ChatClarification;
  /** Durable turn linkage (issue #507): shared by a turn's user+assistant rows. */
  turnId?: string;
  /** Assistant terminal state (issue #507). "complete" is the default; "interrupted"/"partial" render retryable.
   * "pending" (issue #553) is the server's pre-write state for a turn that never finalized. */
  status?: "pending" | "complete" | "partial" | "interrupted" | "failed";
  /**
   * Why the provider stopped generating, from the done event's
   * llm_metrics.finish_reason (issue #573 AC2): "length" marks a response
   * truncated at max_tokens and surfaces the Continue action. Transient
   * display state — not persisted to the session rows (no backend schema
   * change), so it is absent after a reload.
   */
  finishReason?: string;
  /** Durable save acknowledgment, separate from answer completion (UI-002). */
  saveState?: "saving" | "saved" | "failed";
  /** Per-session durable order (issue #507), as returned by the backend. */
  seq?: number | null;
  stopped?: boolean;
  error?: string;
  created_at?: string;
  feedback?: "up" | "down" | null;
}

export interface ChatState {
  // Normalized message storage — O(1) streaming updates on the active message
  messageIds: string[];
  messagesById: Record<string, Message>;
  streamingMessageId: string | null;

  input: string;
  isStreaming: boolean;
  abortFn: (() => void) | null;
  inputError: string | null;
  expandedSources: Set<string>;
  activeChatId: string | null;
  /**
   * Issue #1153 AC5 (F5c): the STORED vault scope of the active session.
   * Bound atomically with activeChatId (loadChat/bindSession); null when no
   * session is active. Follow-up sends in an existing session use THIS
   * scope — never the global vault selector — so a mid-conversation vault
   * switch cannot re-scope an existing session (the backend additionally
   * clamps body.vault_id to the session's stored vault for direct clients).
   */
  activeSessionVaultId: number | null;
  /** Atomic bind of activeChatId + its stored vault scope (issue #1153 AC5). */
  bindSession: (chatId: string | null, vaultId: number | null) => void;
  /**
   * In-flight durable turn save (issue #507 / PRR-003). Revision operations
   * (retry/edit truncate, fork) must await this before issuing server-side
   * history changes so a just-interrupted turn's background batch save can
   * never land AFTER a truncate and resurrect deleted rows.
   */
  pendingTurnPersist: Promise<void> | null;

  /**
   * Every in-flight durable turn save (issue #684 / T1-13-S2-06). The single
   * slot above is overwritten by each new save, so revision operations ALSO
   * drain this registry to wait for older still-unsettled saves before any
   * server-side history change. Entries self-remove when their save settles.
   */
  pendingTurnPersists: Set<Promise<void>>;

  /**
   * Client-side edit-version snapshots (issue #573 AC3), keyed by transcript
   * slot `"<activeChatId>:<index>"`. Editing truncates the session in place
   * and re-sends, so the pre-edit content is snapshotted here to make sibling
   * versions navigable WITHOUT any change to the fork/lineage data model.
   * The live (latest) content is NOT stored here — it lives on the message;
   * the displayed version list is snapshots plus the live content (deduped).
   * In-memory only: cleared on session switch/new chat, absent after reload.
   */
  messageEditVersions: Record<string, string[]>;
  /** Which snapshot version a slot currently displays; absent = live content. */
  activeEditVersion: Record<string, number>;

  // Actions
  addMessage: (message: Message) => void;
  /** Fast streaming path: appends a chunk to content without replacing the full array. */
  appendToMessage: (id: string, chunk: string) => void;
  updateMessage: (id: string, updates: Partial<Message>) => void;
  /**
   * Atomically replace a message ID. Updates messageIds (preserving order),
   * messagesById (moving the entry), and streamingMessageId if it points at
   * oldId. Optionally merges additional updates into the renamed message.
   * No-op if oldId is missing or oldId === newId (with optional merge).
   * Used after persistence to migrate temp client IDs to DB-assigned IDs.
   */
  replaceMessageId: (oldId: string, newId: string, updates?: Partial<Message>) => void;
  /** Trim messages array at the given index (exclusive). */
  removeMessagesFrom: (index: number) => void;
  clearMessages: () => void;
  setInput: (input: string) => void;
  setIsStreaming: (isStreaming: boolean) => void;
  setStreamingMessageId: (id: string | null) => void;
  setAbortFn: (abortFn: (() => void) | null) => void;
  setInputError: (error: string | null) => void;
  setPendingTurnPersist: (p: Promise<void> | null) => void;
  /** Issue #684: register/unregister an in-flight turn save (self-removing). */
  registerPendingTurnPersist: (p: Promise<void>) => void;
  unregisterPendingTurnPersist: (p: Promise<void>) => void;
  toggleSource: (sourceId: string) => void;
  clearExpandedSources: () => void;
  stopStreaming: () => void;
  /** Load a session's messages; `vaultId` (issue #1153 AC5) is the session's
   * STORED vault scope, bound atomically with activeChatId. */
  loadChat: (chatId: string, messages: Message[], vaultId?: number | null) => void;
  newChat: () => void;
  /**
   * Append an edit-version snapshot for a transcript slot (issue #573 AC3).
   * Consecutive duplicates are skipped so re-recording the live content is a
   * no-op when it is already the latest snapshot.
   */
  recordEditVersion: (slotKey: string, content: string) => void;
  /** Set which snapshot version a slot displays (absent entry = live). */
  setActiveEditVersion: (slotKey: string, index: number | null) => void;
  /** Drop snapshots for slots at or after `fromIndex` (stale after a truncate). */
  clearEditVersionsFrom: (fromIndex: number) => void;

  // Legacy compat — converts array to/from normalized shape
  setMessages: (messages: Message[] | ((prev: Message[]) => Message[])) => void;
}

export const useChatStore = create<ChatState>((set, get) => ({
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
  pendingTurnPersists: new Set(),
  messageEditVersions: {},
  activeEditVersion: {},

  bindSession: (chatId, vaultId) => {
    set({ activeChatId: chatId, activeSessionVaultId: vaultId });
  },

  addMessage: (message) => {
    set((state) => ({
      messageIds: [...state.messageIds, message.id],
      messagesById: { ...state.messagesById, [message.id]: message },
    }));
  },

  appendToMessage: (id, chunk) => {
    set((state) => {
      const msg = state.messagesById[id];
      if (!msg) return state;
      return {
        messagesById: {
          ...state.messagesById,
          [id]: { ...msg, content: msg.content + chunk },
        },
      };
    });
  },

  updateMessage: (id, updates) => {
    set((state) => {
      const msg = state.messagesById[id];
      if (!msg) return state;
      return {
        messagesById: {
          ...state.messagesById,
          [id]: { ...msg, ...updates },
        },
      };
    });
  },

  replaceMessageId: (oldId, newId, updates) => {
    set((state) => {
      const msg = state.messagesById[oldId];
      if (!msg) return state;
      // Same-ID merge — apply updates only.
      if (oldId === newId) {
        return updates
          ? {
              messagesById: {
                ...state.messagesById,
                [oldId]: { ...msg, ...updates },
              },
            }
          : state;
      }
      // Reject if the target ID is already in use (would corrupt ordering).
      if (state.messagesById[newId]) return state;
      const newIds = state.messageIds.map((id) => (id === oldId ? newId : id));
      const newById: Record<string, Message> = {};
      for (const k of Object.keys(state.messagesById)) {
        if (k === oldId) continue;
        newById[k] = state.messagesById[k];
      }
      newById[newId] = { ...msg, id: newId, ...(updates ?? {}) };
      return {
        messageIds: newIds,
        messagesById: newById,
        streamingMessageId:
          state.streamingMessageId === oldId ? newId : state.streamingMessageId,
      };
    });
  },

  removeMessagesFrom: (index) => {
    set((state) => {
      const newIds = state.messageIds.slice(0, index);
      const newById: Record<string, Message> = {};
      for (const id of newIds) {
        if (state.messagesById[id]) newById[id] = state.messagesById[id];
      }
      return { messageIds: newIds, messagesById: newById };
    });
  },

  clearMessages: () => {
    set({ messageIds: [], messagesById: {}, expandedSources: new Set(), activeChatId: null, activeSessionVaultId: null, streamingMessageId: null });
  },

  setInput: (input) => set({ input }),
  setIsStreaming: (isStreaming) => set({ isStreaming }),
  setStreamingMessageId: (streamingMessageId) => set({ streamingMessageId }),
  setAbortFn: (abortFn) => set({ abortFn }),
  setInputError: (inputError) => set({ inputError }),
  setPendingTurnPersist: (p) => set({ pendingTurnPersist: p }),
  registerPendingTurnPersist: (p) =>
    set((state) => {
      const next = new Set(state.pendingTurnPersists ?? []);
      next.add(p);
      return { pendingTurnPersists: next };
    }),
  unregisterPendingTurnPersist: (p) =>
    set((state) => {
      if (!state.pendingTurnPersists?.has(p)) return {};
      const next = new Set(state.pendingTurnPersists);
      next.delete(p);
      return { pendingTurnPersists: next };
    }),

  toggleSource: (sourceId) => {
    set((state) => {
      const newSet = new Set(state.expandedSources);
      if (newSet.has(sourceId)) {
        newSet.delete(sourceId);
      } else {
        newSet.add(sourceId);
      }
      return { expandedSources: newSet };
    });
  },

  clearExpandedSources: () => {
    set({ expandedSources: new Set() });
  },

  stopStreaming: () => {
    const { abortFn, messagesById, streamingMessageId } = get();
    if (abortFn) abortFn();

    const updates: Partial<ChatState> = {
      abortFn: null,
      isStreaming: false,
      streamingMessageId: null,
    };

    const targetId = streamingMessageId;
    // Only the ACTIVELY streaming message may be marked stopped. Falling back
    // to the last message when nothing is streaming would stamp a spurious
    // stopped:true on a previous turn's assistant message when Stop is pressed
    // during session creation (UI-003).
    if (targetId) {
      const lastMsg = messagesById[targetId];
      if (lastMsg && lastMsg.role === "assistant") {
        updates.messagesById = {
          ...messagesById,
          [targetId]: { ...lastMsg, stopped: true, candidateSources: undefined },
        };
      }
    }
    set(updates);
  },

  loadChat: (chatId, messages, vaultId) => {
    // Abort any in-flight stream before switching sessions. Otherwise the orphan
    // stream keeps running: its onComplete fires later and the assistant reply is
    // silently dropped (its message id no longer exists), and the new session's
    // composer stays locked in "Generating". The wrapped abortFn (see
    // useSendMessage) also clears the send guard. No-op when nothing is streaming.
    const { abortFn } = get();
    if (abortFn) abortFn();
    const messageIds = messages.map((m) => m.id);
    const messagesById: Record<string, Message> = {};
    for (const m of messages) messagesById[m.id] = m;
    // activeSessionVaultId binds atomically with the session id (issue
    // #1153 AC5): callers pass the session's STORED vault scope.
    set({ activeChatId: chatId, activeSessionVaultId: vaultId ?? null, messageIds, messagesById, expandedSources: new Set(), streamingMessageId: null, isStreaming: false, abortFn: null, messageEditVersions: {}, activeEditVersion: {} });
  },

  newChat: () => {
    // Abort any in-flight stream before starting a new chat (see loadChat).
    const { abortFn } = get();
    if (abortFn) abortFn();
    set({ activeChatId: null, activeSessionVaultId: null, messageIds: [], messagesById: {}, expandedSources: new Set(), streamingMessageId: null, isStreaming: false, abortFn: null, messageEditVersions: {}, activeEditVersion: {} });
  },

  recordEditVersion: (slotKey, content) => {
    if (typeof content !== "string" || content.length === 0) return;
    set((state) => {
      const existing = state.messageEditVersions[slotKey];
      if (existing && existing[existing.length - 1] === content) return state;
      return {
        messageEditVersions: {
          ...state.messageEditVersions,
          [slotKey]: [...(existing ?? []), content],
        },
      };
    });
  },

  setActiveEditVersion: (slotKey, index) => {
    set((state) => {
      if (index === null) {
        if (!(slotKey in state.activeEditVersion)) return state;
        const next = { ...state.activeEditVersion };
        delete next[slotKey];
        return { activeEditVersion: next };
      }
      return { activeEditVersion: { ...state.activeEditVersion, [slotKey]: index } };
    });
  },

  clearEditVersionsFrom: (fromIndex) => {
    set((state) => {
      const versions: Record<string, string[]> = {};
      const active: Record<string, number> = {};
      for (const [slotKey, contents] of Object.entries(state.messageEditVersions)) {
        const idx = Number.parseInt(slotKey.split(":")[1] ?? "", 10);
        if (Number.isInteger(idx) && idx >= fromIndex) continue;
        versions[slotKey] = contents;
        if (slotKey in state.activeEditVersion) {
          active[slotKey] = state.activeEditVersion[slotKey];
        }
      }
      return { messageEditVersions: versions, activeEditVersion: active };
    });
  },

  setMessages: (messages) => {
    const current = get();
    const resolved =
      typeof messages === "function"
        ? messages(current.messageIds.map((id) => current.messagesById[id]))
        : messages;
    const newIds = resolved.map((m) => m.id);
    const newById: Record<string, Message> = {};
    for (const m of resolved) newById[m.id] = m;
    set({ messageIds: newIds, messagesById: newById });
  },
}));

// Selectors — use granular selectors to limit re-renders
export const useMessageIds = () => useChatStore((s) => s.messageIds);
/** Subscribe to a single message by ID — streaming rows only re-render for their own message. */
export const useMessage = (id: string) => useChatStore((s) => s.messagesById[id]);
/** Legacy: full messages array. Triggers re-render when any message changes. */
// NOTE: In zustand 5, the equalityFn argument to useStore is silently ignored.
// useShallow (which uses a ref cache inside the selector) replaces the broken shallow+arg pattern.
export const useChatMessages = () =>
  useChatStore(useShallow((s) => s.messageIds.map((id) => s.messagesById[id])));
export const useChatInput = () => useChatStore((s) => s.input);
export const useChatIsStreaming = () => useChatStore((s) => s.isStreaming);
export const useChatInputError = () => useChatStore((s) => s.inputError);
export const useChatActiveChatId = () => useChatStore((s) => s.activeChatId);
export const useChatStreamingId = () => useChatStore((s) => s.streamingMessageId);

/**
 * Granular selector for the byte length of the currently-streaming assistant
 * message's content. Triggers a re-render every time tokens grow, while
 * intentionally not exposing the full content string. Components use this to
 * drive auto-scroll on token growth without subscribing to the message body.
 * Returns 0 when no message is streaming.
 */
export const useStreamingMessageContentLength = (): number =>
  useChatStore((s) => {
    const id = s.streamingMessageId;
    if (!id) return 0;
    return s.messagesById[id]?.content.length ?? 0;
  });

/**
 * Selector returning the sources of the most recent *completed* assistant
 * message. "Completed" means: not the actively streaming message. The
 * RightPane uses this so its "Sources" tab only re-renders when streaming
 * ends or sources change — never on every token chunk.
 */
export const useLastCompletedAssistantSources = (): Source[] | undefined =>
  useChatStore(
    useShallow((s) => {
      const streamingId = s.streamingMessageId;
      for (let i = s.messageIds.length - 1; i >= 0; i--) {
        const id = s.messageIds[i];
        if (id === streamingId) continue;
        const msg = s.messagesById[id];
        if (msg?.role === "assistant" && msg.sources) return msg.sources;
      }
      return undefined;
    })
  );

/**
 * Candidate evidence of the currently-streaming assistant message (issue #508).
 * Returns undefined when nothing is streaming or the stream has not delivered
 * candidates yet. The array reference is stable between token chunks, so the
 * RightPane only re-renders when the candidate set actually changes.
 */
export const useStreamingCandidateSources = (): Source[] | undefined =>
  useChatStore((s) => {
    const id = s.streamingMessageId;
    if (!id) return undefined;
    return s.messagesById[id]?.candidateSources;
  });

/**
 * Selector returning the wiki refs of the most recent *completed* assistant
 * message. Mirrors useLastCompletedAssistantSources pattern.
 */
export const useLastCompletedAssistantWikiRefs = (): WikiReference[] | undefined =>
  useChatStore(
    useShallow((s) => {
      const streamingId = s.streamingMessageId;
      for (let i = s.messageIds.length - 1; i >= 0; i--) {
        const id = s.messageIds[i];
        if (id === streamingId) continue;
        const msg = s.messagesById[id];
        if (msg?.role === "assistant" && msg.wikiRefs && msg.wikiRefs.length > 0)
          return msg.wikiRefs;
      }
      return undefined;
    })
  );

/**
 * Selector returning the KMS refs of the most recent *completed* assistant
 * message. Mirrors useLastCompletedAssistantWikiRefs.
 */
export const useLastCompletedAssistantKmsRefs = (): KMSReference[] | undefined =>
  useChatStore(
    useShallow((s) => {
      const streamingId = s.streamingMessageId;
      for (let i = s.messageIds.length - 1; i >= 0; i--) {
        const id = s.messageIds[i];
        if (id === streamingId) continue;
        const msg = s.messagesById[id];
        if (msg?.role === "assistant" && msg.kmsRefs && msg.kmsRefs.length > 0)
          return msg.kmsRefs;
      }
      return undefined;
    })
  );

/**
 * Selector returning the citation-confidence record of the most recent
 * *completed* assistant message (issue #965). Mirrors the
 * useLastCompletedAssistant* scan-back pattern so the RightPane can feed the
 * support chips without re-rendering on streaming token growth. Returns the
 * record whenever the message carries the field at all — including an
 * explicitly empty record, which stops the scan so an older message's scores
 * are never paired with a newer message's refs — and undefined when no
 * completed message carries scores, leaving the support chips hidden.
 */
export const useLastCompletedAssistantCitationConfidence = (): Record<string, number> | undefined =>
  useChatStore(
    useShallow((s) => {
      const streamingId = s.streamingMessageId;
      for (let i = s.messageIds.length - 1; i >= 0; i--) {
        const id = s.messageIds[i];
        if (id === streamingId) continue;
        const msg = s.messagesById[id];
        if (msg?.role === "assistant" && msg.citationConfidence)
          return msg.citationConfidence;
      }
      return undefined;
    })
  );

/** Last user message's content (the active query). */
export const useLastUserContent = (): string =>
  useChatStore((s) => {
    for (let i = s.messageIds.length - 1; i >= 0; i--) {
      const msg = s.messagesById[s.messageIds[i]];
      if (msg?.role === "user") return msg.content;
    }
    return "";
  });

/**
 * Returns the assistant-message sources containing the source whose id
 * matches ``sourceId``. RightPane uses this when an inline citation is
 * clicked: the displayed source list should be the parent message's
 * sources, not the latest message's.
 */
export const useSourcesForSourceId = (
  sourceId?: string,
  clickedMessageId?: string | null
): Source[] | undefined =>
  useChatStore(
    useShallow((s) => {
      if (!sourceId) return undefined;
      // Issue #689 (T1-13-K-04): when the evidence selection is anchored to a
      // message (AssistantMessage stores the clicked message id), prefer THAT
      // message's sources even if an earlier message cites the same chunk.
      if (clickedMessageId) {
        const clicked = s.messagesById[clickedMessageId];
        if (clicked?.sources?.some((src) => src.id === sourceId)) {
          return clicked.sources;
        }
      }
      // Fallback for selections whose anchoring message is no longer in the
      // store (removed by truncate/fork/edit), which leave the source
      // selected with no live anchor message id.
      for (let i = 0; i < s.messageIds.length; i++) {
        const msg = s.messagesById[s.messageIds[i]];
        const found = msg?.sources?.some((src) => src.id === sourceId);
        if (found) return msg!.sources;
      }
      return undefined;
    })
  );

/**
 * Returns a JSON-encoded array of every completed (non-streaming)
 * assistant message id. Consumers parse this back to an id array via
 * ``parseCompletedAssistantIds``. Returning a string keeps zustand's
 * default ``Object.is`` equality cheap — re-renders only fire when the
 * set of completed ids actually changes.
 *
 * JSON encoding is used so the separator is unambiguous: message ids are
 * arbitrary strings that may contain any character.
 */
export const useCompletedAssistantMessageIdsKey = (): string =>
  useChatStore((s) => {
    const parts: string[] = [];
    for (const id of s.messageIds) {
      if (id === s.streamingMessageId) continue;
      const msg = s.messagesById[id];
      if (msg?.role === "assistant") parts.push(id);
    }
    return JSON.stringify(parts);
  });

export function parseCompletedAssistantIds(key: string): string[] {
  if (!key) return [];
  try {
    const parsed = JSON.parse(key);
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch {
    return [];
  }
}
