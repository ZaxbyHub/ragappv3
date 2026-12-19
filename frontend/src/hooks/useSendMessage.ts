import { useCallback, useEffect, useRef, useState } from "react";
import {
  chatStream,
  createChatSession,
  addChatMessagesBatch,
  addChatMessagesBatchKeepalive,
  getSettings,
  type ChatMessage,
  type AddMessageRequest,
  type ChatMetadataFilter,
  type ChatSessionMessage,
  type WikiReference,
  type KMSReference,
} from "@/lib/api";
import {
  captureAuthOwner,
  onAuthOwnerReplacement,
  type AuthOwner,
} from "@/lib/api/auth-lifecycle";
import { toast } from "sonner";
import { useChatStore, type Message } from "@/stores/useChatStore";
import { useVaultStore } from "@/stores/useVaultStore";
import { useChatModeStore } from "@/stores/useChatModeStore";
import { useChatShellStore } from "@/stores/useChatShellStore";
import { useLlmHealthStore } from "@/stores/useLlmHealthStore";
import { useSettingsStore } from "@/stores/useSettingsStore";
import { readFeedbackVote, writeFeedbackVote } from "@/lib/chatFeedbackStorage";
import { restoredClarification } from "@/lib/clarification";
import { computeEffectiveChatMode, isLlmHealthKnown, resolveChatModeInputs } from "@/lib/chatMode";
import type { UsedMemory } from "@/lib/api";
// Issue #1078: direct core-module import (not the barrel) so the status
// read below is not hostage to barrel mocks in the test suites.
import { httpStatusOf } from "@/lib/api/core";

// Inline composer cap. The backend imposes no message-length contract
// (ChatMessage.content is an unbounded str), so this is a frontend guard
// only: 100k keeps a bound on the SSE payload while covering long-form
// RAG prompts; larger paste-sized input is routed to attachments by the
// Composer instead (LARGE_PASTE_THRESHOLD).
// Issue #991: the SEND bound is now the server's `chat_message_max_chars`
// (see the cap loader below); this constant remains the fixed draft-STORAGE
// ceiling (decoupled from the cap) and the legacy pre-fetch advisory floor.
export const MAX_INPUT_LENGTH = 100_000;

// Issue #991: advisory display bound while the authoritative server cap is
// unresolved (pending, failed, or legacy-absent). Display/change-feedback
// ONLY — it never authorizes a send.
export const CHAT_INPUT_CAP_ADVISORY = 20_000;

/**
 * Issue #991 cap loader — the SOLE authority for the chat input cap.
 * A per-owner memo resolved by its OWN `getSettings()` fetch; it does not
 * read or write the shared settings store for the cap (PageShell's fill and
 * the store's stale-write guard stay untouched for their existing
 * consumers, and a replacement owner's value can always supersede an older
 * one). Subscribes to auth-owner replacement: the prior owner's in-flight
 * result is discarded and the memo re-arms with an IMMEDIATE refetch for the
 * replacement owner (no send required).
 *
 * Value semantics (four states):
 *  1. fetch fails            -> acquisition failure (sends block);
 *  2. field ABSENT (`undefined`) -> legacy mixed-version server, cap
 *     unknowable (sends block — absence cannot authoritatively mean the
 *     default: a pre-exposure server configured below default also omits
 *     the field);
 *  3. present but null / non-integer / non-finite / < 1 -> failure (block);
 *  4. valid integer >= 1     -> authoritative cap, no ceiling clamp.
 */
interface ChatInputCapMemo {
  owner: AuthOwner;
  promise: Promise<number | null>;
  resolved: number | null;
}
let chatInputCapMemo: ChatInputCapMemo | null = null;
const chatInputCapListeners = new Set<() => void>();

function validateChatInputCap(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isInteger(value) || value < 1) {
    return null;
  }
  return value;
}

async function fetchChatInputCap(): Promise<number | null> {
  const settings = await getSettings();
  // `undefined` (field absent) and `null` both leave the cap unknown.
  return validateChatInputCap(settings?.chat_message_max_chars);
}

export function ensureChatInputCapLoaded(): Promise<number | null> {
  const owner = captureAuthOwner();
  if (chatInputCapMemo && chatInputCapMemo.owner === owner) {
    return chatInputCapMemo.promise;
  }
  const memo: ChatInputCapMemo = { owner, promise: null as unknown as Promise<number | null>, resolved: null };
  memo.promise = fetchChatInputCap().catch(() => null);
  memo.promise.then((value) => {
    // Late resolution against a replaced owner: discard (a fresh memo for
    // the replacement owner was already armed by the replacement listener).
    if (chatInputCapMemo === memo) {
      memo.resolved = value;
      if (value === null) {
        // Acquisition failed for THIS owner (fetch error, legacy-absent
        // field, or malformed value): re-arm so the NEXT attempt refetches —
        // the "Try again" message must be true (review round 1: the memo
        // previously settled null forever and wedged every send until an
        // owner replacement).
        chatInputCapMemo = null;
      }
      for (const listener of [...chatInputCapListeners]) listener();
    }
  });
  chatInputCapMemo = memo;
  return memo.promise;
}

/** Sync read of the loader's per-owner value; null while pending/failed/absent. */
export function resolveChatInputCap(): number | null {
  return chatInputCapMemo?.resolved ?? null;
}

/** Display bound: the resolved cap, or the advisory default while unknown. */
export function chatInputDisplayCap(): number {
  return resolveChatInputCap() ?? CHAT_INPUT_CAP_ADVISORY;
}

export function subscribeChatInputCap(listener: () => void): () => void {
  chatInputCapListeners.add(listener);
  // First subscription arms the per-owner fetch so the counter/gates show
  // the real bound without waiting for a send.
  void ensureChatInputCapLoaded();
  return () => chatInputCapListeners.delete(listener);
}

export function getChatInputCapSnapshot(): number | null {
  return resolveChatInputCap();
}

/**
 * Awaited send admission (issue #991). Every send path — composer submit,
 * retry, regenerate/continue via sendDirect — resolves this BEFORE any
 * destructive or observable action. Blocking is fail-closed: unknown cap
 * (pending, failed, legacy-absent) or over-cap content never reaches the
 * transport, and the message names the bound (or the unavailability).
 */
export async function checkSendAdmissionAsync(
  content: string,
): Promise<{ ok: true; cap: number } | { ok: false; message: string }> {
  const cap = await ensureChatInputCapLoaded();
  if (cap === null) {
    return {
      ok: false,
      message: `Message limit unavailable — couldn't read the server setting. Try again.`,
    };
  }
  if (content.length > cap) {
    return {
      ok: false,
      message: `Input exceeds maximum length of ${cap} characters`,
    };
  }
  return { ok: true, cap };
}

/** Sync advisory feedback bound for change handlers (display-only). */
export function chatInputAdvisoryBlocked(content: string): string | null {
  const bound = chatInputDisplayCap();
  if (content.length > bound) {
    return `Input exceeds maximum length of ${bound} characters`;
  }
  return null;
}

// Owner replacement: discard the prior memo and immediately refetch for the
// replacement owner (the resolved value notifies subscribers).
if (typeof window !== "undefined") {
  onAuthOwnerReplacement(() => {
    chatInputCapMemo = null;
    for (const listener of [...chatInputCapListeners]) listener();
    void ensureChatInputCapLoaded().then((value) => {
      if (value !== null) {
        for (const listener of [...chatInputCapListeners]) listener();
      }
    });
  });
}

/** Test seam: clear the per-owner memo WITHOUT fetching (order-independence). */
export function __resetChatInputCapForTests(): void {
  chatInputCapMemo = null;
  for (const listener of [...chatInputCapListeners]) listener();
}

// Issue #685 (PRR-001): the in-flight turn's persistence handle lives at
// MODULE scope, not only on the hook instance. The first send from /chat
// navigates to /chat/:id, and PageShell keys the page content by pathname —
// ChatShell (and this hook) remount mid-turn, so an instance ref would be
// null in the remounted handleStop and Stop would silently skip persistStop.
// The module slot survives the remount; it is single-slot because sendingRef
// makes turns strictly sequential.
let activeTurnPersistence: CurrentTurnPersistence | null = null;
let activeStreamToken: symbol | null = null;
let stoppingStreamToken: symbol | null = null;

export interface UseSendMessageReturn {
  handleSend: () => Promise<"sent" | "blocked">;
  handleStop: () => void;
  handleKeyDown: (e: React.KeyboardEvent) => void;
  handleInputChange: (e: React.ChangeEvent<HTMLTextAreaElement>) => void;
  /**
   * Send with explicit content + history — does not read or modify composer
   * input state. `opts.restoreRows` (issue #684 / T1-13-S-08) carries the
   * original turn rows a revision already truncated, restored server-side if
   * the replacement is admission-rejected before any content.
   * `opts.revisionDispatch` (issue #991 review PRR-003(b)) marks the retry
   * handoff: the revision raised the store's streaming flag across the
   * destructive window and verified no foreign send synchronously right
   * before dispatching, so the flag must not refuse this dispatch — only a
   * genuinely in-flight sendCore (sendingRef) may.
   */
  sendDirect: (
    content: string,
    historyMessages: Message[],
    opts?: { restoreRows?: Message[]; revisionDispatch?: boolean }
  ) => Promise<void>;
  /** Current pipeline stage (Searching/Reading/Drafting) before content streams, or null. */
  currentStage: string | null;
}

interface CurrentTurnPersistence {
  persistStop: () => void;
  persistPagehide: () => void;
}

export function useSendMessage(
  activeVaultId: number | null,
  refreshHistory: (force?: boolean) => Promise<void>,
  options?: { onSessionCreated?: (sessionId: string) => void }
): UseSendMessageReturn {
  // Actions only, resolved once: zustand action references are stable for
  // the store's lifetime, and taking them via getState() avoids subscribing
  // every consumer of this hook (TranscriptPane) to ALL store changes —
  // a whole-store destructure here re-rendered the transcript tree on every
  // composer keystroke (issue #616).
  const {
    setInput,
    setIsStreaming,
    setAbortFn,
    setInputError,
    addMessage,
    updateMessage,
    replaceMessageId,
    setStreamingMessageId,
  } = useChatStore.getState();

  // Current pipeline stage — set when backend emits a stage SSE event
  const [currentStage, setCurrentStage] = useState<string | null>(null);

  // Atomic guard — prevents double-send from rapid clicks / Enter
  // Issue #815 (review PRR-001): a keepalive save result that settles while
  // the stream is still live stamps the durable seq immediately but defers the
  // id rename to the stream-end choke point (endStreamingRow), so the row
  // heals to its server id once nothing references the temp id anymore.
  const deferredKeepaliveIdRef = useRef<{
    assistantId: string;
    save: ChatSessionMessage;
  } | null>(null);

  const sendingRef = useRef(false);

  // Generation token (issue #507 / UI-003): captured per send, bumped on Stop.
  // Checked after every await — when it no longer matches, the send was
  // cancelled and must not start the stream or append any message.
  const sendGenRef = useRef(0);

  // Lifecycle persistence is owned by this hook so navigation aborts can
  // continue discarding old-session work through the shared store path.
  const currentTurnPersistenceRef = useRef<CurrentTurnPersistence | null>(null);

  // Issue #685: optional binding callback for a session created by the first
  // send. Extracted so sendCore depends on the function identity, not the
  // options object.
  const onSessionCreated = options?.onSessionCreated;

  /**
   * Core send primitive. Accepts content and a history snapshot directly so
   * it doesn't depend on the Zustand input field at all. Both the normal
   * "send from composer" path and the "retry/sendDirect" path go through here.
   */
  const sendCore = useCallback(
    async (
      content: string,
      historyMessages: Message[],
      clearInput: boolean,
      revisionOpts?: { restoreRows?: Message[] }
    ): Promise<boolean> => {
      // Returns whether the send was admitted and started. Every dropped /
      // failed setup path returns false so callers (handleSend → the
      // Composer's deferred cleanup, issue #991 review PRR-001) never run
      // "sent" cleanup for a message that never went out.
      if (sendingRef.current) return false;
      sendingRef.current = true;
      setIsStreaming(true);
      const gen = ++sendGenRef.current;
      const streamToken = Symbol("chat-stream");
      activeStreamToken = streamToken;
      stoppingStreamToken = null;

      // Issue #815 (review PRR-001): a keepalive save result that settles
      // while the stream is still live stamps the durable seq immediately
      // but defers the id rename to the stream-end choke point, so the row
      // heals to its server id once nothing references the temp id anymore.
      // Declared before the abort-handle closure below because that closure
      // can run during session creation (UI-003), before the rest of the
      // hook body has executed.
      const healDeferredKeepaliveId = () => {
        const deferred = deferredKeepaliveIdRef.current;
        deferredKeepaliveIdRef.current = null;
        if (deferred && useChatStore.getState().streamingMessageId !== deferred.assistantId) {
          migrateId(deferred.assistantId, deferred.save);
        }
      };
      // UI-003: install the abort handle BEFORE the first await. A Stop
      // pressed during session creation (while no stream exists to abort)
      // invalidates this send's generation so generation can never start
      // afterward with no visible Stop control.
      setAbortFn(() => {
        const ownsActive = activeStreamToken === streamToken && sendGenRef.current === gen;
        const ownsStop = stoppingStreamToken === streamToken;
        if (!ownsActive && !ownsStop) return;
        activeStreamToken = null;
        stoppingStreamToken = null;
        sendGenRef.current += 1;
        useChatStore.setState({ isStreaming: false, abortFn: null, streamingMessageId: null });
        // A keepalive result can only be pending once a stream existed, but keeping
        // this stream-end path on the same heal as the others makes the enumeration
        // exhaustive (reviewer round-4 note).
        healDeferredKeepaliveId();
        sendingRef.current = false;
      });

      const currentState = useChatStore.getState();
      let sessionId: number;
      // Issue #685 / external review F-004: only a send that actually CREATED
      // a session may fire the binding callback — follow-up sends on an
      // existing session must not re-navigate (a session switch racing the
      // create would otherwise bounce the user back to the created id).
      let createdSession = false;
      // Issue #781 (UI-R1-05): resolve the vault for THIS send at the point
      // of use. With exactly one accessible vault there is nothing to choose
      // between, so the send proceeds in that vault — without overwriting
      // the persisted "All Vaults" selection that Documents/Search scoping
      // rely on (no setActiveVault, no localStorage write). The resolved id
      // scopes both the created session and the streamed turn; zero or
      // multiple accessible vaults keep the gate, but with a message that
      // names the constraint and the control instead of contradicting the
      // composer's own "All Vaults" affordance.
      //
      // PR #845 review follow-up (Copilot): the resolution must run for
      // EVERY send, not only session creation — a follow-up in the
      // auto-created session re-enters with activeChatId set, and an
      // unresolved null vault_id makes /chat/stream 403 for non-admins
      // ("Searching all vaults requires admin access"). With exactly one
      // accessible vault that is the only vault the session could belong
      // to, so scoping follow-ups to it is safe.
      let sendVaultId = activeVaultId;
      if (!sendVaultId) {
        const { vaults } = useVaultStore.getState();
        if (vaults.length === 1) {
          sendVaultId = vaults[0].id;
        }
      }

      if (currentState.activeChatId) {
        sessionId = parseInt(currentState.activeChatId);
        // Issue #1153 AC5 (F5c): the STORED vault scope of the active
        // session is authoritative for follow-ups — a mid-conversation
        // global vault switch must never re-scope an existing session.
        // The scope was bound atomically at load/create/fork time; an
        // unbound existing session (legacy path that lost the binding)
        // blocks loudly instead of silently sending the global scope.
        const storedScope = useChatStore.getState().activeSessionVaultId;
        if (typeof storedScope === "number") {
          sendVaultId = storedScope;
        } else {
          // Unbound existing session (legacy in-flight session from before
          // this deploy): REFETCH the stored scope and BLOCK loudly when it
          // cannot be resolved — an existing session never sends an
          // unresolved or globally-scoped vault (issue #1153 AC5, F5c; the
          // backend clamp is defense in depth, not a substitute).
          try {
            const api = await import("@/lib/api");
            if (typeof api.getChatSession !== "function") {
              throw new Error("session detail unavailable");
            }
            const detail = await api.getChatSession(sessionId);
            // Per-send ownership (review 4.5 round 3): BOTH the send
            // generation and the active session must still be ours before
            // ANY store mutation — a stop-and-resend in the same session
            // bumps the generation, so the stale lookup rebinds nothing.
            if (
              sendGenRef.current === gen &&
              useChatStore.getState().activeChatId === sessionId.toString()
            ) {
              useChatStore
                .getState()
                .bindSession?.(sessionId.toString(), detail.vault_id ?? null);
            }
            if (typeof detail.vault_id !== "number") {
              throw new Error("session has no stored vault");
            }
            sendVaultId = detail.vault_id;
          } catch {
            // Ownership guard on the FAILURE path too, with the SAME
            // per-send generation check: a stale lookup (superseded by a
            // session switch OR by a newer send in this session) must not
            // clear the replacement's streaming state, abort handle, or
            // send guard (review 4.5 rounds 2-3).
            if (
              sendGenRef.current === gen &&
              useChatStore.getState().activeChatId === sessionId.toString()
            ) {
              setInputError(
                "Couldn't determine this session's vault — reload the conversation and try again."
              );
              setIsStreaming(false);
              setAbortFn(null);
              sendingRef.current = false;
            }
            return false;
          }
        }
      } else {
        if (!sendVaultId) {
          setInputError(
            "Pick a vault to chat in — choose one from the vault selector, or create a vault."
          );
          setIsStreaming(false);
          setAbortFn(null);
          sendingRef.current = false;
          return false;
        }
        try {
          const newSession = await createChatSession({ vault_id: sendVaultId });
          sessionId = newSession.id;
          // Issue #1153 AC5: bind the created session's stored scope
          // atomically with its id (the session lives in sendVaultId).
          // Optional chain per the repo's mock-tolerance convention.
          useChatStore
            .getState()
            .bindSession?.(newSession.id.toString(), sendVaultId);
          createdSession = true;
        } catch (err) {
          console.error("Failed to create chat session:", err);
          // Issue #1078: shape-tolerant status read — apiClient rejects with
          // a normalized Error whose status is top-level, so a single-tier
          // `response.status` read never saw the 403 and the permission
          // branch was dead in production.
          const status = httpStatusOf(err);
          setInputError(
            status === 403
              ? "You don't have permission to chat in this vault."
              : "Failed to start chat session. Please check your connection."
          );
          setIsStreaming(false);
          setAbortFn(null);
          sendingRef.current = false;
          return false;
        }
      }

      if (sendGenRef.current !== gen) {
        // Cancelled while the session was being created — do not stream,
        // do not append any message (no dangling assistant bubble).
        return false;
      }

      // Issue #685: a newly created session must be bound across ALL identity
      // mirrors (chat store, shell store, URL) before any continuation runs.
      // Invoked after the generation check so a send stopped during session
      // creation does not navigate, and only for created sessions (F-004).
      if (createdSession) {
        onSessionCreated?.(sessionId.toString());
      }

      const turnId =
        typeof crypto !== "undefined" && "randomUUID" in crypto
          ? crypto.randomUUID()
          : `turn-${Date.now()}-${Math.random().toString(36).slice(2)}`;

      const userMessage: Message = {
        id: Date.now().toString(),
        role: "user",
        content,
        turnId,
      };
      const assistantMessageId = (Date.now() + 1).toString();
      // Pre-populate mode from the requested effective mode so the badge shows
      // immediately as the response streams. The backend's "mode" SSE event
      // (handled below) overrides this if a fallback was applied server-side.
      const assistantMessage: Message = {
        id: assistantMessageId,
        role: "assistant",
        content: "",
        turnId,
      };

      const chatMessages: ChatMessage[] = [
        // Issue #1343: echo the stored clarification marker so the server can
        // render the user's selected name into the pending question. Only
        // the last history entry's marker can apply, so only it is sent.
        ...historyMessages.map((m, i) => ({
          role: m.role,
          content: m.content,
          ...(i === historyMessages.length - 1 ? restoredClarification(m) : {}),
        })),
        { role: "user", content },
      ];

      addMessage(userMessage);
      addMessage(assistantMessage);
      setStreamingMessageId(assistantMessageId);

      if (clearInput) {
        setInput("");
        setInputError(null);
      }

      // Accumulate wiki refs from the SSE stream so they can be persisted with the message.
      let streamedWikiRefs: WikiReference[] = [];
      // Accumulate KMS refs from the SSE stream so they can be persisted with the message.
      let streamedKmsRefs: KMSReference[] = [];
      // Synchronous accumulator of the streamed answer. onComplete/onError
      // and the persist paths need the FULL content immediately, so they read
      // this mirror rather than the (frame-coalesced) store row.
      let streamedContent = "";
      // Turn-scoped store coalescer (UI-PERF-2). It lives in this closure —
      // not in a per-instance React hook — because the first message of a new
      // chat navigates to /chat/:id mid-turn and PageShell remounts this hook
      // (see #685 notes above): a hook-owned coalescer dies with the old
      // instance and the answer would only appear at onComplete. The store is
      // global, so writing to it from the closure survives the remount.
      // `contentFinalized` is set by onFinalContent so a pending frame can
      // never overwrite the repaired text.
      let contentFinalized = false;
      let flushRaf: number | null = null;
      let flushTimer: ReturnType<typeof setTimeout> | null = null;
      const cancelScheduledContentFlush = () => {
        if (flushRaf !== null) {
          cancelAnimationFrame(flushRaf);
          flushRaf = null;
        }
        if (flushTimer !== null) {
          clearTimeout(flushTimer);
          flushTimer = null;
        }
      };
      // Drain: write the full accumulated content now (skipped once
      // onFinalContent finalized the message).
      const flushStreamedContent = () => {
        cancelScheduledContentFlush();
        if (contentFinalized) return;
        updateMessage(assistantMessageId, { content: streamedContent });
      };
      const scheduleContentFlush = () => {
        if (flushRaf !== null || flushTimer !== null) return;
        if (typeof requestAnimationFrame !== "undefined") {
          flushRaf = requestAnimationFrame(() => {
            flushRaf = null;
            flushStreamedContent();
          });
        } else {
          flushTimer = setTimeout(() => {
            flushTimer = null;
            flushStreamedContent();
          }, 50);
        }
      };
      // Issue #554: accumulate provider reasoning deltas for this turn.
      // Reasoning is transient display state — it becomes a typed
      // "reasoning" part at completion and is never persisted to the
      // session rows (no backend schema change).
      let streamedReasoning = "";
      let reasoningStartedAt: number | null = null;
      let reasoningLastAt: number | null = null;
      let reasoningMetrics: { durationMs?: number; tokensEstimate?: number } | null =
        null;

      // Resolve effective chat mode using the same logic as the Composer
      // toggle so the highlighted mode and the sent payload never diverge.
      // Read .getState() (not hook subscriptions) to capture values at send
      // time and avoid stale closures.
      // Issue #1254: the default is the SERVER's saved value (the `settings`
      // slice PageShell fills), never the Settings form, and a health state
      // that has never been probed (`lastCheckedAt === null`) is unknown, not
      // down, so it applies no fallback.
      // Review F-009: the same resolveChatModeInputs the Composer uses.
      const health = useLlmHealthStore.getState();
      const effectiveMode = computeEffectiveChatMode(
        resolveChatModeInputs({
          stored: useChatModeStore.getState().chatMode,
          serverDefault: useSettingsStore.getState().settings?.default_chat_mode,
          healthKnown: isLlmHealthKnown(health),
          thinkingProbe: health.thinking,
          instantProbe: health.instant,
        })
      );

      // Optimistically attribute the in-flight assistant message to the
      // requested mode so the badge shows immediately. The "mode" SSE event
      // below overwrites this if the server applied a fallback.
      updateMessage(assistantMessageId, { mode: effectiveMode });

      // Persist a turn durably (issue #507): one ordered, all-or-nothing batch
      // per turn. status "complete" on success, "interrupted" for a partially
      // streamed turn, "failed" after a mid-stream server error with partial
      // content — none of these are ever saved as a successful answer, and
      // no empty assistant row is persisted (LIVE-01); explicit Stop/pagehide
      // may persist the user row by itself. A failed batch
      // commits nothing server-side, so the visible retry below can never
      // duplicate a successful sibling write (UI-002).
      // Carry the server-issued seq onto the migrated rows: durableKeepSeq
      // (the Retry/Edit truncate anchor) treats a missing seq as "not
      // durable", so dropping it deletes earlier saved turns (#683).
      const migrateId = (oldId: string, saveResult: ChatSessionMessage) => {
        const dbId = String(saveResult.id);
        if (dbId === oldId) {
          updateMessage(oldId, { saveState: "saved", seq: saveResult.seq });
          return;
        }
        // Issue #685 (external review F-009): route the mirror rename through
        // the shared guarded helpers so the key format has one source of
        // truth; a storage exception here must never fail the durable save
        // that already succeeded server-side (best-effort mirror).
        try {
          const vote = readFeedbackVote(oldId);
          if (vote !== null) {
            writeFeedbackVote(dbId, vote);
            writeFeedbackVote(oldId, null);
          }
        } catch {
          // Helpers already guard; this is belt-and-braces for any unexpected
          // storage surface — the vote simply stays under the old key.
        }
        replaceMessageId(oldId, dbId, {
          created_at: saveResult.created_at,
          saveState: "saved",
          seq: saveResult.seq,
        });
        const shell = useChatShellStore.getState();
        if (shell.selectedEvidenceMessageId === oldId) {
          shell.setSelectedEvidenceMessageId(dbId);
        }
        if (shell.evidenceReturnFocusId === oldId) {
          shell.setEvidenceReturnFocusId(dbId);
        }
      };

      type PersistOptions = {
        allowEmptyAssistant?: boolean;
        keepalive?: boolean;
      };

      const buildTurnPayload = (
        assistantStatus: "complete" | "interrupted" | "failed",
        allowEmptyAssistant: boolean,
      ) => {
        const storeState = useChatStore.getState();
        const assistantMsg = storeState.messagesById[assistantMessageId];
        const userMsg = storeState.messagesById[userMessage.id];
        // Abandoned stream (loadChat/newChat cleared the store): skip both
        // saves so no dangling rows land in the old session (issue #235).
        if (!assistantMsg || !userMsg) return null;

        // Stop/pagehide can run before coalesced content reaches the store.
        const assistantContent = streamedContent || assistantMsg.content;
        if (!assistantContent.trim() && !allowEmptyAssistant) {
          // LIVE-01/PRR-001: pre-content server failures are never persisted.
          // Issue #689 (T1-13-K-05): the generic empty-response text is only
          // for streams that ended with no content AND no error — a real,
          // already-stamped cause (admission/capacity, network, 5xx, interrupt)
          // must not be overwritten by the persistence guard.
          if (!assistantMsg.error) {
            updateMessage(assistantMessageId, {
              error: "The model returned an empty response. Try again.",
            });
          }
          return null;
        }

        const messages: AddMessageRequest[] = [
          { role: "user", content, turn_id: turnId },
        ];
        if (assistantContent.trim()) {
          messages.push({
            role: "assistant",
            content: assistantContent,
            sources: assistantMsg.sources ?? undefined,
            memories: assistantMsg.memoriesUsed ?? undefined,
            wiki_refs: streamedWikiRefs.length > 0 ? streamedWikiRefs : undefined,
            kms_refs: streamedKmsRefs.length > 0 ? streamedKmsRefs : undefined,
            mode: assistantMsg.mode,
            turn_id: turnId,
            status: assistantStatus,
            citation_confidence: assistantMsg.citationConfidence,
            unverifiable_claims: assistantMsg.unverifiableClaims,
            currency_warnings: assistantMsg.currencyWarnings,
            citation_enforcement: assistantMsg.citationEnforcement,
            clarification: assistantMsg.clarification,
          });
        }
        return { assistantMsg, messages };
      };

      let turnPersistenceClaimed = false;
      // Issue #815 (review PRR-001): a keepalive save result that settles
      // while the stream is still live stamps the durable seq immediately but
      // must NOT rename the row (the stream's appends still address the temp
      // id). The rename is deferred to here — the single choke point every
      // stream-end path funnels through — so the row heals to its server id
      // once nothing references the temp id anymore. Without it the tail row
      // would keep a numeric temp id and the next Retry/Edit would ship a
      // bogus expected_tail_id (a false 409).
      const endStreamingRow = () => {
        setStreamingMessageId(null);
        healDeferredKeepaliveId();
      };

      const claimTurnPersistence = (): boolean => {
        if (turnPersistenceClaimed) return false;
        turnPersistenceClaimed = true;
        return true;
      };

      const persistTurn = (
        assistantStatus: "complete" | "interrupted" | "failed",
        options: PersistOptions = {},
      ): Promise<void> => {
        const prepared = buildTurnPayload(
          assistantStatus,
          options.allowEmptyAssistant ?? false,
        );
        if (!prepared) return Promise.resolve();

        if (options.keepalive) {
          const persistPromise = addChatMessagesBatchKeepalive(sessionId, prepared.messages);
          // Issue #815: the keepalive save is durable server-side the moment
          // the request lands; when the page outlives it (bfcache restore,
          // canceled unload) the resolved save results must migrate into the
          // store rows — same migrateId forwarding as the normal path — so
          // durableKeepSeq/observedTail cover these rows and a later
          // Retry/Edit truncate cannot delete the turn. The migration lives
          // INSIDE the registered pending-save chain (revision operations
          // await it before computing the truncate boundary) and never
          // throws into the pagehide caller; no refreshHistory here (the
          // sidebar heals on the next interaction).
          const { assistantMsg } = prepared;
          const tracked = persistPromise
            .then((saved) => {
              if (!saved) return;
              const [userSaveResult, assistantSaveResult] = saved;
              if (userSaveResult) migrateId(userMessage.id, userSaveResult);
              if (assistantMsg && assistantSaveResult) {
                // Issue #815 CI round (issue552 suite): a canceled unload can
                // fire pagehide while the stream is STILL LIVE — the stream's
                // appends and the terminal path keep referencing the temp
                // assistant id, so renaming it mid-stream orphans them. The
                // durable SEQ is the payload the Retry/Edit anchor needs;
                // stamp it immediately, and only run the full id migration
                // once this row is no longer the live streaming row (the
                // true page-death/bfcache case — where nothing else ever
                // will).
                const state = useChatStore.getState();
                if (state.streamingMessageId === assistantMessageId) {
                  state.updateMessage(assistantMessageId, {
                    saveState: "saved",
                    seq: assistantSaveResult.seq,
                  });
                  deferredKeepaliveIdRef.current = {
                    assistantId: assistantMessageId,
                    save: assistantSaveResult,
                  };
                  return;
                }
                migrateId(assistantMessageId, assistantSaveResult);
              }
            })
            .catch((err) => {
              // The keepalive save already succeeded server-side; a failure
              // here is only the local mirror. Log it rather than swallowing
              // it silently (out-of-band review M-19).
              console.error("Failed to mirror the keepalive save into the store:", err);
            });
          const { setPendingTurnPersist, registerPendingTurnPersist } = useChatStore.getState();
          setPendingTurnPersist(tracked);
          registerPendingTurnPersist?.(tracked);
          void tracked.finally(() => {
            if (useChatStore.getState().pendingTurnPersist === tracked) {
              useChatStore.getState().setPendingTurnPersist(null);
            }
            useChatStore.getState().unregisterPendingTurnPersist?.(tracked);
          });
          return tracked;
        }

        const persistPromise = (async () => {
          const { assistantMsg, messages } = prepared;
          if (messages.length > 1) {
            updateMessage(assistantMessageId, { saveState: "saving" });
          }
          updateMessage(userMessage.id, { saveState: "saving" });
          try {
            const saved = await addChatMessagesBatch(sessionId, messages);
            const [userSaveResult, assistantSaveResult] = saved;
            if (userSaveResult) migrateId(userMessage.id, userSaveResult);
            if (assistantMsg && assistantSaveResult) {
              migrateId(assistantMessageId, assistantSaveResult);
            }
            await refreshHistory(true);
            useChatShellStore.getState().requestSessionListRefresh();
          } catch (err) {
            console.error("Failed to save chat messages:", err);
            if (messages.length > 1) {
              updateMessage(assistantMessageId, { saveState: "failed" });
            }
            updateMessage(assistantMessageId, {
              error: "Couldn't save this exchange. Retry to avoid losing it.",
            });
            updateMessage(userMessage.id, { saveState: "failed" });
          }
        })();
        // PRR-003: expose the in-flight save so revision operations can await
        // it. Issue #684 (T1-13-S2-06): also register it in the all-in-flight
        // registry — the single slot is overwritten by a newer save, but a
        // revision must wait for EVERY unsettled save.
        const { setPendingTurnPersist, registerPendingTurnPersist } = useChatStore.getState();
        setPendingTurnPersist(persistPromise);
        registerPendingTurnPersist?.(persistPromise);
        void persistPromise.finally(() => {
          if (useChatStore.getState().pendingTurnPersist === persistPromise) {
            useChatStore.getState().setPendingTurnPersist(null);
          }
          useChatStore.getState().unregisterPendingTurnPersist?.(persistPromise);
        });
        return persistPromise;
      };

      // Issue #684 (T1-13-S-08): restore the original turn a revision already
      // truncated when the replacement was admission-rejected before any
      // content — the one terminal outcome where the server provably wrote
      // nothing for the replacement (the stream route returns at the
      // admission gate, before the durable user pre-write). Re-save the rows
      // (server-side append), then mirror locally with the new ids/seqs.
      const restoreRevisedTurn = async (rows: Message[]) => {
        try {
          const payload: AddMessageRequest[] = rows.map((m) => ({
            role: m.role === "assistant" ? "assistant" : "user",
            content: typeof m.content === "string" ? m.content : "",
            ...restoredClarification(m),
          }));
          const saved = await addChatMessagesBatch(sessionId, payload);
          const storeState = useChatStore.getState();
          const failedIdx = storeState.messageIds.indexOf(userMessage.id);
          if (failedIdx >= 0) storeState.removeMessagesFrom(failedIdx);
          for (const row of rows) {
            useChatStore.getState().addMessage({ ...row, saveState: "saving" });
          }
          const tailIds = useChatStore.getState().messageIds.slice(-rows.length);
          tailIds.forEach((localId, i) => {
            if (saved[i]) migrateId(localId, saved[i]);
          });
          // Mirror the ordinary persist path's sidebar bookkeeping (review
          // F-004): the restore is a real server write, so the session list
          // must reflect the new updated_at instead of going stale.
          await refreshHistory(true);
          useChatShellStore.getState().requestSessionListRefresh();
          toast.error("Couldn't regenerate — kept your original answer.");
        } catch (err) {
          console.error("Failed to restore the revised turn:", err);
          toast.error("Couldn't update conversation history");
        }
      };

      const turnPersistence: CurrentTurnPersistence = {
        persistStop: () => {
          if (!claimTurnPersistence()) return;
          updateMessage(assistantMessageId, {
            content: streamedContent,
            status: "interrupted",
            candidateSources: undefined,
          });
          currentTurnPersistenceRef.current = null;
          if (activeTurnPersistence === turnPersistence) activeTurnPersistence = null;
          void persistTurn("interrupted", { allowEmptyAssistant: true });
        },
        persistPagehide: () => {
          if (!claimTurnPersistence()) return;
          currentTurnPersistenceRef.current = null;
          if (activeTurnPersistence === turnPersistence) activeTurnPersistence = null;
          void persistTurn("interrupted", {
            allowEmptyAssistant: true,
            keepalive: true,
          });
        },
      };
      currentTurnPersistenceRef.current = turnPersistence;
      activeTurnPersistence = turnPersistence;

      const clearTurnPersistence = () => {
        if (currentTurnPersistenceRef.current === turnPersistence) {
          currentTurnPersistenceRef.current = null;
        }
        if (activeTurnPersistence === turnPersistence) {
          activeTurnPersistence = null;
        }
      };

      // Metadata filter (issue #510 AC-16): snapshot at send time from the
      // same store the Composer edits. Only non-empty fields are forwarded;
      // the whole object is omitted (undefined) when nothing is set so the
      // request body never carries an empty metadata_filter.
      const modeStoreState = useChatModeStore.getState();
      const filterTags = modeStoreState.metadataFilterTags
        .split(",")
        .map((tag) => tag.trim())
        .filter((tag) => tag.length > 0);
      const metadataFilter: ChatMetadataFilter = {};
      if (modeStoreState.metadataFilterDateFrom) {
        metadataFilter.date_from = modeStoreState.metadataFilterDateFrom;
      }
      if (modeStoreState.metadataFilterDateTo) {
        metadataFilter.date_to = modeStoreState.metadataFilterDateTo;
      }
      if (filterTags.length > 0) {
        metadataFilter.tags = filterTags;
      }
      if (modeStoreState.metadataFilterAuthor) {
        metadataFilter.author = modeStoreState.metadataFilterAuthor;
      }

      // Document scope (issue #514 AC-23): snapshot at send time — it scopes
      // exactly THIS question.
      const scopeDocumentIds = modeStoreState.scopeDocumentIds;

      const abort = chatStream(
        chatMessages,
        {
          onRetired: () => {
            if (activeStreamToken !== streamToken || sendGenRef.current !== gen) return;
            activeStreamToken = null;
            sendGenRef.current++;
            clearTurnPersistence();
            sendingRef.current = false;
            setCurrentStage(null);
            useChatStore.setState({ isStreaming: false, abortFn: null, streamingMessageId: null });
            healDeferredKeepaliveId();
          },
          onMessage: (chunk) => {
            setCurrentStage(null);
            // Coalesce SSE appends behind requestAnimationFrame (UI-PERF-2):
            // without this, every token chunk updates the store, re-renders
            // MarkdownMessage, and re-runs the full remark/rehype parse of
            // the entire accumulated content (O(n²) in message length).
            // The turn-scoped coalescer above writes the store once per frame
            // (with a timer fallback), bounding reparse frequency independent
            // of token rate while preserving live citation rendering.
            // Once onFinalContent replaced the text with the repaired answer,
            // a late chunk must not grow streamedContent: onComplete persists
            // that mirror, so the saved turn would diverge from what is shown.
            if (contentFinalized) return;
            streamedContent += chunk;
            scheduleContentFlush();
          },
          onSources: (sources) => {
            updateMessage(assistantMessageId, { sources });
          },
          onMemories: (memories: UsedMemory[]) => {
            updateMessage(assistantMessageId, { memoriesUsed: memories });
          },
          onWiki: (wikiRefs: WikiReference[]) => {
            streamedWikiRefs = wikiRefs;
            updateMessage(assistantMessageId, { wikiRefs });
          },
          onKMS: (kmsRefs: KMSReference[]) => {
            streamedKmsRefs = kmsRefs;
            updateMessage(assistantMessageId, { kmsRefs });
          },
          onPublishedKmsInContext: (included) => {
            if (sendGenRef.current !== gen) return;
            if (useChatStore.getState().streamingMessageId !== assistantMessageId) return;
            updateMessage(assistantMessageId, { publishedKmsInContext: included });
          },
          onMode: (mode) => {
            updateMessage(assistantMessageId, { mode });
          },
          onStage: (stage) => {
            setCurrentStage(stage);
          },
          onEvidenceCandidates: (candidates) => {
            // Late candidates from a cancelled send must never attach to a
            // newer message: only the message this stream is actively
            // streaming may receive them.
            if (sendGenRef.current !== gen) return;
            if (useChatStore.getState().streamingMessageId !== assistantMessageId) return;
            updateMessage(assistantMessageId, { candidateSources: candidates });
          },
          onReasoning: (chunk) => {
            // Issue #554: provider reasoning deltas accumulate locally and
            // become a typed part at completion — they never enter
            // message.content or the turn's streamed-content coalescer.
            if (sendGenRef.current !== gen) return;
            const now = Date.now();
            if (reasoningStartedAt === null) reasoningStartedAt = now;
            reasoningLastAt = now;
            streamedReasoning += chunk;
          },
          onReasoningMetrics: (metrics) => {
            // Provider-measured reasoning accounting from the done event,
            // preferred over the locally measured fallback span below.
            if (sendGenRef.current !== gen) return;
            reasoningMetrics = metrics;
          },
          onFinalContent: (content) => {
            // Backend stripped invalid citations: adopt the cleaned content so
            // the hallucinated [S#] chip is removed from the rendered message
            // and from what onComplete persists. The replace SUPERSEDES all
            // buffered streaming tokens, so cancel any pending coalesced flush
            // and mark the content finalized — otherwise a later flush would
            // overwrite this cleaned content with stale, citation-dirty text.
            cancelScheduledContentFlush();
            contentFinalized = true;
            streamedContent = content;
            updateMessage(assistantMessageId, { content });
          },
          // FR-004: capture citation confidence and unverifiable claims from done event.
          onCitationConfidence: (confidence) => {
            updateMessage(assistantMessageId, { citationConfidence: confidence });
          },
          onUnverifiableClaims: (claims) => {
            updateMessage(assistantMessageId, { unverifiableClaims: claims });
          },
          // Issue #510 (AC-17 / UI-004): currency warnings and citation
          // enforcement outcome from the done event. These ARE persisted —
          // persistTurn (addChatMessagesBatch) writes them onto the
          // assistant message row via the currency_warnings /
          // citation_enforcement columns, so they re-render on session
          // reload.
          onCurrencyWarnings: (warnings) => {
            updateMessage(assistantMessageId, { currencyWarnings: warnings });
          },
          onCitationEnforcement: (enforcement) => {
            updateMessage(assistantMessageId, { citationEnforcement: enforcement });
          },
          // Issue #1343: persisted with the turn (clarification column) and
          // echoed on this history item with the next request.
          onClarification: (clarification) => {
            updateMessage(assistantMessageId, { clarification });
          },
          // Issue #573 (AC2): why the provider stopped generating. "length"
          // (max_tokens truncation) is surfaced on the message so the
          // transcript can offer a Continue action. Transient display state
          // — persistTurn does not write it (no backend schema change).
          onFinishReason: (reason) => {
            updateMessage(assistantMessageId, { finishReason: reason });
          },
          onError: (error) => {
            // An orphan stream must not clean up a newer send. A pagehide save
            // leaves this generation alive so its later terminal callback can
            // still clear the UI, while a session switch/Stop bumps the token
            // and makes this callback a no-op.
            if (sendGenRef.current !== gen || activeStreamToken !== streamToken) return;
            activeStreamToken = null;
            // Write the full streamed content now (UI-PERF-2): a per-frame
            // store write may still be pending, and the partial tail must not
            // be lost (skipped if onFinalContent already finalized this message).
            flushStreamedContent();
            console.error("Chat stream error:", error);
            const isAbort =
              error.name === "AbortError" || /aborted|abort/i.test(error.message);
            if (isAbort) {
              // Shared transport-abort branch: mark stopped, never silently
              // retried, and do not persist here. Explicit Stop claims its
              // save before invoking this abort path.
              updateMessage(assistantMessageId, { candidateSources: undefined });
              clearTurnPersistence();
              setIsStreaming(false);
              setAbortFn(null);
              endStreamingRow();
              sendingRef.current = false;
              return;
            }
            const ownsPersistence = claimTurnPersistence();
            clearTurnPersistence();
            if (error.name === "ChatInterruptedError") {
              // CHAT-004: EOF before the completion marker. Mark the turn
              // retryable, keep the partial answer visible, and persist it as
              // "interrupted" — never as a successful answer.
              updateMessage(assistantMessageId, {
                status: "interrupted",
                error: "Response interrupted. You can retry.",
                candidateSources: undefined,
              });
              setCurrentStage(null);
              setIsStreaming(false);
              setAbortFn(null);
              endStreamingRow();
              sendingRef.current = false;
              if (ownsPersistence) void persistTurn("interrupted");
              return;
            }
            const isNetworkError =
              /failed to fetch|networkerror|network request failed|load failed/i.test(
                error.message
              );
            const friendlyMessage = isNetworkError
              ? "Connection lost. Check your network and try again."
              : error.message;
            // PRR-001: a server-side failure (backend error frame or generic
            // stream exception) must not lose the turn. Stamp the terminal
            // status and persist it — persistTurn's empty-content guard keeps
            // pre-content failures unpersisted (LIVE-01), while a partial
            // answer lands durably with status "failed" instead of vanishing
            // on reload.
            updateMessage(assistantMessageId, {
              status: "failed",
              error: friendlyMessage,
              candidateSources: undefined,
            });
            setCurrentStage(null);
            setIsStreaming(false);
            setAbortFn(null);
            endStreamingRow();
            sendingRef.current = false;
            if (ownsPersistence) void persistTurn("failed");
            // Issue #684 (T1-13-S-08): ADMISSION_REJECTED is emitted by the
            // route-level CHAT gate strictly BEFORE the durable user-row
            // pre-write, so this code provably means nothing was written for
            // the replacement — a revision that already truncated the
            // original turn restores it instead of losing the Q&A. Engine-side
            // admission rejections arrive AFTER the pre-write and are relabeled
            // ADMISSION_REJECTED_PREWRITTEN by the route when the pre-write
            // landed (restoring would
            // append the original after the pre-written replacement user row
            // and duplicate the question); other pre-content failures and any
            // partial-content turn keep today's behavior (the latter is
            // already durable via the save above).
            if (
              revisionOpts?.restoreRows &&
              !streamedContent.trim() &&
              (error as { code?: string }).code === "ADMISSION_REJECTED"
            ) {
              void restoreRevisedTurn(revisionOpts.restoreRows);
            }
          },
          onComplete: async () => {
            // A pagehide callback may have already claimed the one-shot save.
            // Terminal cleanup still belongs to this live generation; only the
            // durable persistence call is skipped when the claim is consumed.
            if (sendGenRef.current !== gen || activeStreamToken !== streamToken) return;
            activeStreamToken = null;
            const ownsPersistence = claimTurnPersistence();
            clearTurnPersistence();
            // Flush any buffered streaming content before reading store state
            // (UI-PERF-2): rAF-batched appends may not have fired yet when the
            // stream completes, so synchronously drain the buffer to avoid
            // persisting truncated content (the tail would be lost otherwise).
            flushStreamedContent();
            // The done event delivered the final sources — the streaming-only
            // candidate preview is obsolete.
            const completedContent =
              streamedContent || useChatStore.getState().messagesById[assistantMessageId]?.content || "";
            updateMessage(assistantMessageId, {
              candidateSources: undefined,
              status: ownsPersistence ? (completedContent.trim() ? "complete" : "failed") : "interrupted",
            });
            // Issue #554: if the model reasoned, attach the typed reasoning
            // part so the collapsible "Thinking for Ns" block renders.
            // Duration/tokens prefer the provider-measured values from the
            // done event; the locally measured span and a chars//4 estimate
            // are the fallback when the backend did not report them. Parts
            // are transient display state — persistTurn never writes them.
            if (streamedReasoning.length > 0) {
              const durationMs =
                reasoningMetrics?.durationMs ??
                (reasoningStartedAt !== null && reasoningLastAt !== null
                  ? reasoningLastAt - reasoningStartedAt
                  : 0);
              const tokensEstimate =
                reasoningMetrics?.tokensEstimate ??
                Math.max(1, Math.floor(streamedReasoning.length / 4));
              updateMessage(assistantMessageId, {
                parts: [
                  {
                    kind: "reasoning",
                    text: streamedReasoning,
                    durationMs,
                    tokensEstimate,
                  },
                ],
              });
            }
            setCurrentStage(null);
            setIsStreaming(false);
            setAbortFn(null);
            endStreamingRow();
            sendingRef.current = false;
            if (ownsPersistence) await persistTurn("complete");
          },
        },
        sendVaultId ?? undefined,
        effectiveMode,
        useChatModeStore.getState().temperature,
        useChatModeStore.getState().retrievalMode,
        useChatModeStore.getState().citationMode,
        Object.keys(metadataFilter).length > 0 ? metadataFilter : undefined,
        scopeDocumentIds ?? undefined,
        // Issue #553: opt this turn into the server-side durable write — the
        // server pre-writes the user row (status "pending") before the first
        // token and finalizes the assistant row under this turn_id, so a
        // proxy drop, tab close, or crash never loses the turn. persistTurn
        // (still called at the terminal events below) becomes an idempotent
        // reconcile against those rows.
        { sessionId, turnId },
      );

      // The scope applied to this question only — it is consumed once the
      // message has been sent so it never leaks into a later question.
      if (scopeDocumentIds) {
        useChatModeStore.getState().clearScopeDocumentIds();
      }

      // Wrap the raw abort so any caller that aborts the stream — the Stop
      // button OR a session switch routed through the store (loadChat/newChat) —
      // also clears the hook-local in-flight guard. Without this, aborting via
      // navigation would leave sendingRef stuck true and block the next send.
      // Stop-path candidate clearing lives in stopStreaming, which owns the
      // message write in that flow.
      // A stale-generation exit here means a newer send superseded this one
      // mid-setup (issue #991 review PRR-001 adjudication): the transport was
      // already initiated and the newer generation owns the flow, so the
      // caller still reports the send as admitted — reporting "blocked" would
      // run "sent"-class cleanup for a stream that is live.
      if (activeStreamToken !== streamToken || sendGenRef.current !== gen) return true;
      setAbortFn(() => {
        const ownsActive = activeStreamToken === streamToken && sendGenRef.current === gen;
        const ownsStop = stoppingStreamToken === streamToken;
        if (!ownsActive && !ownsStop) return;
        activeStreamToken = null;
        stoppingStreamToken = null;
        abort();
        clearTurnPersistence();
        sendingRef.current = false;
      });
      // The stream lifecycle is callback-driven from here; the synchronous
      // setup (session binding, row pre-write, transport initiation) has
      // completed, so the send is admitted.
      return true;
    },
    [
      setInput,
      setIsStreaming,
      setAbortFn,
      setInputError,
      addMessage,
      updateMessage,
      replaceMessageId,
      setStreamingMessageId,
      setCurrentStage,
      activeVaultId,
      refreshHistory,
      onSessionCreated,
    ]
  );

  /**
   * Normal send — reads content from the Zustand input field. Returns the
   * admission result (issue #991): "blocked" leaves the composer input,
   * draft, and attachments untouched (the Composer defers its cleanup until
   * "sent"), "sent" means the content passed the awaited server-cap gate
   * and was handed to the send pipeline.
   */
  const handleSend = useCallback(async (): Promise<"sent" | "blocked"> => {
    const { input: currentInput, isStreaming: currentIsStreaming, activeChatId: currentChatId } =
      useChatStore.getState();
    if (!currentInput.trim() || currentIsStreaming || sendingRef.current) {
      return "blocked";
    }
    // Issue #991 (PRR-008): trim once — the awaited gate measures exactly the
    // string the transport will send (the server caps the trimmed payload).
    const content = currentInput.trim();
    // Issue #991: await the AUTHORITATIVE server cap before any side effect.
    const admission = await checkSendAdmissionAsync(content);
    if (!admission.ok) {
      setInputError(admission.message);
      return "blocked";
    }
    // Issue #991 review PRR-001: the composer stayed editable across the
    // admission await. A newer draft or a chat switch invalidates this
    // submission — return "blocked" leaving the newer text (and the draft it
    // will re-persist) fully intact for the user's next gesture.
    const latest = useChatStore.getState();
    if (latest.input !== currentInput || latest.activeChatId !== currentChatId) {
      return "blocked";
    }
    const { messageIds, messagesById } = latest;
    const history = messageIds.map((id) => messagesById[id]);
    const admitted = await sendCore(content, history, true);
    return admitted ? "sent" : "blocked";
  }, [setInputError, sendCore]);

  /**
   * Direct send — accepts content and history explicitly.
   * Used for retry / regenerate so it doesn't touch the composer input.
   */
  const sendDirect = useCallback(
    async (
      content: string,
      historyMessages: Message[],
      opts?: { restoreRows?: Message[]; revisionDispatch?: boolean }
    ) => {
      const restoreDroppedRevision = async () => {
        if (!opts?.restoreRows?.length) return;
        try {
          // Issue #991 review delta: the server truncate already succeeded, so
          // a local-only restore dies on reload. Re-append the rows server-side
          // (same batch shape as restoreRevisedTurn) and mirror locally; the
          // client rows keep their local ids until the next reload reconciles.
          const activeChat = useChatStore.getState().activeChatId;
          const sessionId = activeChat ? parseInt(activeChat) : NaN;
          if (Number.isNaN(sessionId)) throw new Error("no active session");
          const payload: AddMessageRequest[] = opts.restoreRows.map((m) => ({
            role: m.role === "assistant" ? "assistant" : "user",
            content: typeof m.content === "string" ? m.content : "",
            ...restoredClarification(m),
          }));
          const saved = await addChatMessagesBatch(sessionId, payload);
          for (const row of opts.restoreRows) {
            useChatStore.getState().addMessage({ ...row, saveState: "saving" });
          }
          const tailIds = useChatStore.getState().messageIds.slice(-opts.restoreRows.length);
          tailIds.forEach((localId, i) => {
            const save = saved[i];
            if (save) {
              // String server id + saved metadata (same shape as migrateId —
              // passing the save object itself breaks the store's id keys).
              useChatStore
                .getState()
                .replaceMessageId(localId, String(save.id), {
                  saveState: "saved",
                  seq: save.seq,
                });
            }
          });
          await refreshHistory(true);
          toast.error("Couldn't resend the message — your original turn was restored.");
        } catch (err) {
          console.error("Failed to restore the dropped revision:", err);
          toast.error("Couldn't restore the original turn after the failed retry.");
        }
      };
      const { isStreaming: currentIsStreaming } = useChatStore.getState();
      // A revision dispatch crosses this guard with the streaming flag still
      // raised (the revision's own window protection — TranscriptPane
      // PRR-003(b)); its synchronous foreign-send check already ran, so only
      // sendingRef may refuse it. A plain dispatch keeps today's guard.
      const flagBlocks = opts?.revisionDispatch ? false : currentIsStreaming;
      if (flagBlocks || sendingRef.current) {
        // Issue #991 review PRR-003: a revision already truncated the server
        // history and removed the rows; a dropped resend must restore the
        // original turn server-side, never silently drop it.
        await restoreDroppedRevision();
        return;
      }
      // Issue #991 backstop gate: the retry/edit entries validate before any
      // destructive step, but sendDirect itself must never carry over-cap
      // content to the transport.
      const admission = await checkSendAdmissionAsync(content);
      if (!admission.ok) {
        // A revision dispatch owns the raised flag until sendCore takes it;
        // this exit never reaches sendCore, so release it here (a no-op for
        // plain dispatches, whose flag is already false).
        if (opts?.revisionDispatch) useChatStore.setState({ isStreaming: false });
        await restoreDroppedRevision();
        setInputError(admission.message);
        return;
      }
      const admitted = await sendCore(content, historyMessages, false, opts);
      if (!admitted) await restoreDroppedRevision();
    },
    [setInputError, sendCore, refreshHistory]
  );

  const handleStop = useCallback(() => {
    // Invalidate the in-flight generation BEFORE touching the store: a Stop
    // pressed during session creation has no stream to abort, and without
    // this bump the send would start generating once creation resolved.
    const stopToken = activeStreamToken;
    activeStreamToken = null;
    stoppingStreamToken = stopToken;
    sendGenRef.current += 1;
    // Issue #685 (PRR-001): the mounted instance may be a REMOUNT (PageShell
    // keys page content by pathname, so the first-send navigate replaces the
    // hook) whose ref never saw the in-flight turn — the module slot still
    // holds it, so Stop persists the interrupted turn across the remount.
    const persistence = currentTurnPersistenceRef.current ?? activeTurnPersistence;
    persistence?.persistStop();
    useChatStore.getState().stopStreaming();
    sendingRef.current = false;
  }, []);

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      // IME guard: don't send while composing CJK or other multi-key input
      if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
        e.preventDefault();
        handleSend();
      }
    },
    [handleSend]
  );

  const handleInputChange = useCallback(
    (e: React.ChangeEvent<HTMLTextAreaElement>) => {
      const value = e.target.value;
      setInput(value);
      // Issue #991: advisory change feedback against the display bound (the
      // resolved server cap, or the advisory default while unknown). This
      // hook member has no production caller (the Composer handles input
      // changes itself) — kept as an inert backstop on the same bound source.
      const blocked = chatInputAdvisoryBlocked(value);
      if (blocked !== null) {
        setInputError(blocked);
      } else {
        setInputError(null);
      }
    },
    [setInput, setInputError]
  );

  useEffect(() => {
    const handlePagehide = () => {
      // Issue #685 (PRR-001): fall back to the module slot — a PageShell
      // remount replaces this instance before pagehide, and the surviving
      // handle (installed by the pre-remount send) must still fire.
      const persistence = currentTurnPersistenceRef.current ?? activeTurnPersistence;
      persistence?.persistPagehide();
    };
    window.addEventListener("pagehide", handlePagehide);
    return () => window.removeEventListener("pagehide", handlePagehide);
  }, []);

  return { handleSend, handleStop, handleKeyDown, handleInputChange, sendDirect, currentStage };
}
