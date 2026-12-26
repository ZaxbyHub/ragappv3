// frontend/src/components/chat/TranscriptPane.tsx

import { useRef, useEffect, useState, useCallback, useMemo, memo } from "react";
import { useNavigate } from "react-router-dom";
import { motion, AnimatePresence } from "framer-motion";
import {
  Sparkles,
  Database,
  ArrowDown,
  AlignLeft,
  GitCompare,
  ListChecks,
  Quote,
  AlertTriangle,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { MessageBubble } from "./MessageBubble";
import { AssistantMessage } from "./AssistantMessage";
import { WaitingIndicator } from "./WaitingIndicator";
import { StageIndicator } from "./StageIndicator";
import { Composer } from "./Composer";
import { FollowUpSuggestions } from "./FollowUpSuggestions";
import { ContinueAction } from "./ContinueAction";
import { VersionStepper } from "./VersionStepper";
import { deriveFollowUps } from "@/lib/followUpSuggestions";
import {
  useChatStore,
  useMessageIds,
  useMessage,
  useStreamingMessageContentLength,
} from "@/stores/useChatStore";
import { useVaultStore } from "@/stores/useVaultStore";
import { useAuthStore } from "@/stores/useAuthStore";
import { useChatShellStore } from "@/stores/useChatShellStore";
import { useSendMessage, checkSendAdmissionAsync, chatInputAdvisoryBlocked } from "@/hooks/useSendMessage";
import { useChatHistory } from "@/hooks/useChatHistory";
import {
  forkChatSession, getChatSession, truncateChatSession,
  addChatMessagesBatch, type AddMessageRequest,
} from "@/lib/api";
// Issue #1078: direct core-module import (not the barrel) so the status
// read below is not hostage to barrel mocks in the test suites.
import { httpStatusOf } from "@/lib/api/core";
import { mapSessionMessage } from "@/lib/chatMessageMapper";
import { restoredClarification } from "@/lib/clarification";
import { toast } from "sonner";
import type { Message } from "@/stores/useChatStore";

// =============================================================================
// Types
// =============================================================================

interface TranscriptPaneProps {
  className?: string;
  /**
   * Issue #685 (T1-13-S2-02): called synchronously when a send creates a new
   * session, so the owning page can bind the shell's activeSessionId and the
   * /chat/:id URL to it. Optional — harnesses that render the pane (or the
   * underlying hook) without a router pass nothing and the binding is skipped.
   */
  onSessionCreated?: (sessionId: string) => void;
}

interface EmptyTranscriptProps {
  onPromptClick: (prompt: string) => void;
  hasIndexedDocs: boolean;
  /** Issue #1153 AC4: render the choose-a-vault empty state (no single
   * vault selected while accessible vaults hold indexed documents). */
  showChooseVaultState?: boolean;
  onNavigateToDocuments?: () => void;
  vaultName?: string | null;
  documentCount?: number;
}

// =============================================================================
// Constants
// =============================================================================

const SUGGESTED_PROMPTS = [
  { text: "Summarize the uploaded documents with citations", Icon: AlignLeft },
  { text: "Find contradictions or conflicts across sources", Icon: GitCompare },
  { text: "Create an action-item list from the documents", Icon: ListChecks },
  { text: "Show the strongest evidence for the main conclusion", Icon: Quote },
];

// =============================================================================
// EmptyTranscript
// =============================================================================

export function EmptyTranscript({
  onPromptClick,
  hasIndexedDocs,
  showChooseVaultState = false,
  onNavigateToDocuments,
  vaultName,
  documentCount,
}: EmptyTranscriptProps) {
  return (
    <div className="flex h-full flex-col items-center justify-center px-4 py-16" role="region" aria-label="Empty transcript">
      <motion.div
        initial={{ opacity: 0, y: 16 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.35 }}
        className="flex max-w-md flex-col items-center text-center"
      >
        <div className="mb-6 flex h-16 w-16 items-center justify-center rounded-2xl bg-primary/10 border border-border" aria-hidden>
          <Sparkles className="h-8 w-8 text-primary" aria-hidden />
        </div>

        {showChooseVaultState ? (
          // Issue #1153 AC4: no single vault selected while accessible vaults
          // hold indexed documents — the transcript asks for a vault choice,
          // not for an upload.
          <>
            <h2 className="mb-2 text-lg font-semibold text-foreground">
              Choose a vault to start chatting
            </h2>
            <p className="mb-8 text-sm text-muted-foreground">
              Your documents live in specific vaults. Pick one from the vault
              selector above to ask questions about its indexed documents.
            </p>
          </>
        ) : (
          <>
        <h2 className="mb-2 text-lg font-semibold text-foreground">
          {hasIndexedDocs ? "What would you like to know?" : "Upload documents to get started"}
        </h2>

        {hasIndexedDocs && vaultName && (
          <p className="mb-2 text-xs text-muted-foreground">
            {documentCount && documentCount > 0
              ? `Searching ${documentCount} document${documentCount === 1 ? "" : "s"} in `
              : "Searching "}
            <span className="font-medium text-foreground/80">{vaultName}</span>
          </p>
        )}

        <p className="mb-8 text-sm text-muted-foreground">
          {hasIndexedDocs
            ? "Select a prompt below or type your own question."
            : "Add documents to your vault to start chatting."}
        </p>

        {hasIndexedDocs ? (
          // #868: native list semantics — the previous div role="list" with
          // plain button children was a critical aria-required-children
          // violation on /chat empty transcripts. The grid layout lives on
          // the <ul> unchanged; each prompt button sits in an <li>.
          <ul className="grid w-full grid-cols-1 gap-2.5 sm:grid-cols-2" aria-label="Suggested prompts">
            {SUGGESTED_PROMPTS.map((prompt, i) => (
              <li key={i}>
                <button
                  onClick={() => onPromptClick(prompt.text)}
                  className="group flex w-full items-start gap-3 rounded-xl border border-border bg-card p-4 text-left transition-all duration-200 hover:border-primary/30 hover:bg-accent/5 hover:-translate-y-0.5 hover:shadow-xs focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
                  aria-label={`Use prompt: ${prompt.text}`}
                >
                  <prompt.Icon className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground group-hover:text-primary transition-colors" aria-hidden />
                  <span className="text-sm font-medium">{prompt.text}</span>
                </button>
              </li>
            ))}
          </ul>
        ) : (
          <Button onClick={onNavigateToDocuments} className="gap-2" aria-label="Go to documents page">
            <Database className="h-4 w-4" aria-hidden />
            Go to Documents
          </Button>
        )}
          </>
        )}
      </motion.div>
    </div>
  );
}

// =============================================================================
// MessageRow — granular subscriber per message to avoid full-list re-renders
// =============================================================================

interface MessageRowProps {
  messageId: string;
  isLast: boolean;
  isStreaming: boolean;
  streamingMessageId: string | null;
  userInitial: string;
  activeSessionId: string | null;
  showDebug: boolean;
  highlightedId: string | null;
  currentStage: string | null;
  onRetry: () => void;
  onEdit: (messageId: string, content: string) => void;
  onFork?: (messageId: string) => void;
  onFeedback: (messageId: string, feedback: "up" | "down" | null) => void;
  /** Issue #573 (AC2): continue a length-truncated assistant response. */
  onContinue: (messageId: string, payload: { content: string }) => void;
  /** Issue #573 (AC3): transcript-slot index backing this row's edit versions. */
  editSlotIndex: number;
  onSelectEditVersion: (messageId: string, index: number, liveContent: string) => void;
}

const EMPTY_EDIT_VERSIONS: Record<string, string[]> = {};
const EMPTY_ACTIVE_VERSIONS: Record<string, number> = {};

const MessageRow = memo(function MessageRow({
  messageId,
  isLast,
  isStreaming,
  streamingMessageId,
  userInitial,
  activeSessionId,
  showDebug,
  highlightedId,
  currentStage,
  onRetry,
  onEdit,
  onFork,
  onFeedback,
  onContinue,
  editSlotIndex,
  onSelectEditVersion,
}: MessageRowProps) {
  const message = useMessage(messageId);
  // Issue #573 (AC3): per-row edit-version subscriptions (partial store
  // mocks in existing suites lack the maps — the ?? fallbacks keep them
  // rendering).
  const editVersionsMap = useChatStore((s) => s.messageEditVersions) ?? EMPTY_EDIT_VERSIONS;
  const activeEditVersionsMap = useChatStore((s) => s.activeEditVersion) ?? EMPTY_ACTIVE_VERSIONS;
  const activeChatId = useChatStore((s) => s.activeChatId);
  if (!message) return null;

  // Coerce types for safety
  const safeMessage: Message = {
    ...message,
    id: String(message.id ?? messageId),
    role: (message.role === "user" || message.role === "assistant") ? message.role : "user",
    content: typeof message.content === "string" ? message.content : String(message.content ?? ""),
  };

  const isAssistantStreaming = isStreaming && isLast && safeMessage.role === "assistant" && streamingMessageId === messageId;
  const isHighlighted = highlightedId === messageId;

  // Issue #573 (AC3) / #685: sibling versions for this row's transcript slot.
  // Resolution rule (shared with handleSelectEditVersion): while a pointer is
  // set the snapshots list is complete and authoritative; otherwise the live
  // content is the implicit newest version (deduped against the last
  // snapshot). Computed inside the row so the parent never subscribes to
  // message bodies (#616).
  const slotKey =
    safeMessage.role === "user" && activeChatId ? `${activeChatId}:${editSlotIndex}` : null;
  const slotSnapshots = slotKey ? editVersionsMap[slotKey] ?? [] : [];
  const slotPointer = slotKey ? activeEditVersionsMap[slotKey] : undefined;
  // Issue #685 (TQ-sibling-batch-03-06): the displayed content resolves from
  // the version pointer AT RENDER TIME — outside the streaming gate so an
  // older version stays displayed while a follow-up send streams. The store's
  // `content` always holds the LIVE text the send paths serialize as LLM
  // history; this override is display-only (it also seeds the edit composer
  // through onEdit, so editing from an old version keeps the pre-#685
  // lineage semantics).
  let displayedContent = safeMessage.content;
  if (slotPointer !== undefined && slotSnapshots.length > 0) {
    const clampedPointer =
      slotPointer >= slotSnapshots.length ? Math.max(slotSnapshots.length - 1, 0) : slotPointer;
    displayedContent = slotSnapshots[clampedPointer];
  }
  let rowEditVersions: Array<{ label: string; content: string }> = [];
  let rowEditActiveIndex = 0;
  if (!isStreaming && safeMessage.role === "user" && slotKey) {
    const snapshots = slotSnapshots;
    const activeStored = slotPointer;
    let contents: string[];
    let activeIndex: number;
    if (activeStored !== undefined) {
      contents = snapshots;
      activeIndex =
        activeStored >= contents.length ? Math.max(contents.length - 1, 0) : activeStored;
    } else {
      contents =
        snapshots.length > 0 && snapshots[snapshots.length - 1] === safeMessage.content
          ? snapshots
          : [...snapshots, safeMessage.content];
      activeIndex = contents.length - 1;
    }
    if (contents.length > 1) {
      rowEditActiveIndex = activeIndex;
      rowEditVersions = contents.map((content, i) => ({
        label: i === contents.length - 1 ? "Current edit" : `Version ${i + 1}`,
        content,
      }));
    }
  }

  // Persisted terminal status (issue #507): an interrupted/partial/failed
  // turn must never look like a successful answer after reload. The
  // live-stream error paths already stamp `error` on the message (which
  // renders its own retry banner inside AssistantMessage), so this banner
  // targets the restored rows — status set, no error string. Never shown
  // while a stream is active. "pending" (issue #553) counts as interrupted
  // for assistant rows: it marks a turn the server pre-wrote but never
  // finalized (crash mid-generation) — the answer never arrived, so the
  // turn stays retryable.
  const showInterruptedStatusBanner =
    safeMessage.role === "assistant" &&
    !isStreaming &&
    !safeMessage.error &&
    (safeMessage.status === "interrupted" ||
      safeMessage.status === "partial" ||
      safeMessage.status === "pending" ||
      safeMessage.status === "failed");

  return (
    <div className={isHighlighted ? "ring-2 ring-primary/50 rounded-xl transition-all duration-500" : undefined}>
      {safeMessage.role === "assistant" ? (
        <>
          <AnimatePresence mode="wait">
            {isAssistantStreaming && !safeMessage.content && currentStage ? (
              <StageIndicator key="stage" stage={currentStage as "Searching" | "Reading" | "Drafting"} />
            ) : isAssistantStreaming && !safeMessage.content ? (
              <WaitingIndicator key="waiting" />
            ) : (
              <AssistantMessage
                key="message"
                message={safeMessage}
                isStreaming={isAssistantStreaming}
                showDebug={showDebug}
                onRetry={onRetry}
                onFork={onFork ? () => onFork(messageId) : undefined}
                sessionId={String(activeSessionId ?? "")}
                messageFeedback={safeMessage.feedback}
                onFeedback={(fb) => onFeedback(messageId, fb)}
              />
            )}
          </AnimatePresence>
          {showInterruptedStatusBanner && (
            <div
              className="mt-3 flex items-start gap-2 rounded-sm border border-warning/40 bg-warning/10 px-3 py-2"
              role="status"
              data-interrupted-status={safeMessage.status}
            >
              <AlertTriangle className="h-4 w-4 shrink-0 text-warning mt-0.5" aria-hidden />
              <div className="min-w-0">
                <p className="text-xs font-medium text-warning">
                  {safeMessage.status === "partial"
                    ? "Response is incomplete — you can retry."
                    : safeMessage.status === "failed"
                      ? "Response failed — you can retry."
                      : "Response interrupted — you can retry."}
                </p>
                {/* Retry only makes sense for the latest exchange — the shared
                    handleRetry trims from the last user message. */}
                {isLast && (
                  <Button
                    variant="link"
                    size="sm"
                    className="h-auto p-0 mt-1 text-warning text-xs"
                    onClick={onRetry}
                  >
                    Retry
                  </Button>
                )}
              </div>
            </div>
          )}
          {/* Issue #573 (AC2): a response truncated at max_tokens
              (finish_reason "length") offers Continue — resending with the
              truncated content as prior context. Latest turn only: the
              continuation appends to the live exchange, like Retry. */}
          {!isAssistantStreaming &&
            isLast &&
            safeMessage.finishReason === "length" && (
              <ContinueAction
                content={safeMessage.content}
                onContinue={(payload) => onContinue(messageId, payload)}
              />
            )}
        </>
      ) : (
        <>
          <MessageBubble
            message={{ ...safeMessage, content: displayedContent }}
            isStreaming={isAssistantStreaming}
            isEditDisabled={isStreaming}
            onFork={onFork ? () => onFork(messageId) : undefined}
            userInitial={userInitial}
            onEdit={onEdit}
          />
          {/* Issue #573 (AC3): edited turns keep navigable sibling versions
              (client-side snapshots; the fork/lineage model is unchanged). */}
          {rowEditVersions.length > 1 && (
            <VersionStepper
              versions={rowEditVersions}
              activeIndex={rowEditActiveIndex}
              onSelectIndex={(index) => onSelectEditVersion(messageId, index, safeMessage.content)}
            />
          )}
        </>
      )}
    </div>
  );
});

// =============================================================================
// TranscriptPane
// =============================================================================

export function TranscriptPane({ className, onSessionCreated }: TranscriptPaneProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const navigate = useNavigate();

  const messageIds = useMessageIds() ?? [];
  // Selector-scoped subscriptions (issue #616): destructuring the whole
  // store re-rendered the entire transcript tree on every composer input
  // event. Actions are stable zustand references; selecting primitives
  // individually scopes re-renders to the fields this component uses.
  const isStreaming = useChatStore((s) => s.isStreaming);
  const streamingMessageId = useChatStore((s) => s.streamingMessageId);
  const setInput = useChatStore((s) => s.setInput);
  const removeMessagesFrom = useChatStore((s) => s.removeMessagesFrom);
  const updateMessage = useChatStore((s) => s.updateMessage);
  const loadChat = useChatStore((s) => s.loadChat);
  const recordEditVersion = useChatStore((s) => s.recordEditVersion);
  const setActiveEditVersion = useChatStore((s) => s.setActiveEditVersion);
  const clearEditVersionsFrom = useChatStore((s) => s.clearEditVersionsFrom);

  // Reactive active-vault selector (F-2): see the same change in Composer —
  // selecting getActiveVault never re-renders when `vaults` arrives.
  // Optional chain per the repo's render-path mock-tolerance convention.
  const activeVault = useVaultStore((s) =>
    s.vaults?.find((v) => v.id === s.activeVaultId)
  );
  const vaultId = useVaultStore((s) => s.activeVaultId);

  const authUser = useAuthStore((s) => s.user);
  const userInitial = (authUser?.full_name || authUser?.username || "U")[0].toUpperCase();

  const activeSessionId = useChatShellStore((s) => s.activeSessionId);

  const { refreshHistory } = useChatHistory(vaultId);
  const { handleSend, handleStop, sendDirect, currentStage } = useSendMessage(vaultId, refreshHistory, {
    onSessionCreated,
  });

  const [showScrollButton, setShowScrollButton] = useState(false);
  // setIsAtBottom is retained for legacy components that read isAtBottom via
  // refs higher up the tree; the auto-scroll logic itself uses isAtBottomRef
  // exclusively to avoid stale closures.
  const [, setIsAtBottom] = useState(true);
  const showDebug = import.meta.env.DEV;
  const [highlightedMessageId, setHighlightedMessageId] = useState<string | null>(null);
  const [isForking, setIsForking] = useState(false);
  const isForkingRef = useRef(false);
  // Issue #684 (T1-13-S-04): synchronous in-flight guard for the revision
  // handlers (Retry/Edit). Unlike the render-time `isStreaming` check, this ref
  // is set before the handler's first await, so a second synchronous click
  // cannot double-fire the server call.
  const revisionInFlightRef = useRef(false);

  // Ref-backed pinned-bottom state — read inside scroll callbacks without
  // creating stale closures over isAtBottom (which is captured by useEffect).
  const isAtBottomRef = useRef(true);

  // Owner of the jump-to-answer highlight timer (issue #689 / T1-13-S2-10):
  // a second jump within 1.5s must cancel the first jump's timer instead of
  // letting it clear the newer highlight early.
  const highlightTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // User intent flag: once the user manually scrolls up, we stop auto-scroll
  // until they click "New messages" or reach the bottom themselves.
  const userScrolledUpRef = useRef(false);

  // Reactive token-length selector. Recomputes when streaming content grows;
  // does NOT subscribe to the full message body or sources/feedback fields.
  const streamingContentLength = useStreamingMessageContentLength();

  const hasIndexedDocs = activeVault
    ? (activeVault.indexed_file_count ?? 0) > 0
    : false;

  // Issue #1153 AC4 (F4c): with "All Vaults" selected (activeVaultId null),
  // the vault the empty state points at is ambiguous — when at least one
  // accessible vault has INDEXED documents, the empty state must ask the
  // user to choose a vault rather than claiming there is nothing to chat
  // over. file_count is NOT the signal: pending/failed uploads do not count
  // (indexed_file_count mirrors the backend's files.status='indexed' count).
  const allVaults = useVaultStore((s) => s.vaults);
  const noSingleVaultSelected = vaultId == null;
  const anyAccessibleVaultIndexed = (allVaults ?? []).some(
    (v) => (v.indexed_file_count ?? 0) > 0
  );
  const showChooseVaultState = noSingleVaultSelected && anyAccessibleVaultIndexed;

  /**
   * Centralized auto-scroll using normal document flow.
   * No virtualizer — just scroll the container to its bottom.
   */
  const scrollToBottomNow = useCallback(
    (behavior: ScrollBehavior = "auto") => {
      if (messageIds.length === 0) return;
      const el = scrollRef.current;
      if (!el) return;
      el.scrollTo({ top: el.scrollHeight, behavior });
    },
    [messageIds.length]
  );

  // New-message auto-scroll: triggered when messageIds.length changes.
  useEffect(() => {
    if (messageIds.length === 0) return;
    if (!isAtBottomRef.current || userScrolledUpRef.current) return;
    scrollToBottomNow("auto");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messageIds.length]);

  // Viewport-resize re-pin (issue #689 review PRR-003): opening/closing the
  // below-lg evidence sheet pads <main> by 45vh, which shrinks or grows this
  // scroll container WITHOUT a scroll event — a bottom-pinned user would
  // silently end up half a viewport above the newest content. Re-pin on
  // container size changes when the user is still pinned. (ResizeObserver is
  // stubbed to a no-op in tests, so the callback never fires there.)
  useEffect(() => {
    if (typeof ResizeObserver === "undefined") return;
    const el = scrollRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => {
      if (messageIds.length === 0) return;
      if (!isAtBottomRef.current || userScrolledUpRef.current) return;
      el.scrollTo({ top: el.scrollHeight, behavior: "auto" });
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [messageIds.length]);

  // Token-growth auto-scroll: triggered when the active streaming message's
  // content length grows. ``messageIds.length`` does not change during
  // streaming, so the previous count-based effect missed every chunk.
  useEffect(() => {
    if (streamingContentLength === 0) return;
    if (!isAtBottomRef.current || userScrolledUpRef.current) return;
    scrollToBottomNow("auto");
  }, [streamingContentLength, scrollToBottomNow]);

  // After streaming completes, dynamic content (markdown headings, code
  // blocks, source cards) re-renders and changes height. Re-pin to the
  // bottom one more time if the user is still pinned.
  const wasStreamingRef = useRef(isStreaming);
  useEffect(() => {
    const wasStreaming = wasStreamingRef.current;
    wasStreamingRef.current = isStreaming;
    if (wasStreaming && !isStreaming) {
      if (isAtBottomRef.current && !userScrolledUpRef.current) {
        // Wait for the post-stream re-render to settle (source cards, etc).
        const t = setTimeout(() => scrollToBottomNow("auto"), 50);
        return () => clearTimeout(t);
      }
    }
  }, [isStreaming, scrollToBottomNow]);

  // Single evidence:jump-to-answer listener
  useEffect(() => {
    const handler = (e: Event) => {
      const { sourceId, messageId } = (
        e as CustomEvent<{ sourceId: string; messageId?: string | null }>
      ).detail;
      const { messageIds: ids, messagesById } = useChatStore.getState();
      const citesSource = (id: string) =>
        messagesById[id]?.sources?.some((s) => s.id === sourceId) ?? false;
      // Prefer the message the evidence selection came from when it still
      // exists and actually cites the source; otherwise fall back to the
      // first message citing it (selections whose anchoring message has
      // left the store have no anchor).
      let msgId: string | null = null;
      if (messageId && messagesById[messageId] && citesSource(messageId)) {
        msgId = messageId;
      } else {
        const idx = ids.findIndex((id) => citesSource(id));
        if (idx >= 0) msgId = ids[idx];
      }
      if (msgId) {
        const el = scrollRef.current?.querySelector(`[data-message-id="${msgId}"]`);
        el?.scrollIntoView({ behavior: "smooth", block: "center" });
        setHighlightedMessageId(msgId);
        if (highlightTimerRef.current !== null) {
          clearTimeout(highlightTimerRef.current);
        }
        highlightTimerRef.current = setTimeout(() => {
          setHighlightedMessageId(null);
          highlightTimerRef.current = null;
        }, 1500);
      }
    };
    window.addEventListener("evidence:jump-to-answer", handler);
    return () => {
      window.removeEventListener("evidence:jump-to-answer", handler);
      if (highlightTimerRef.current !== null) {
        clearTimeout(highlightTimerRef.current);
        highlightTimerRef.current = null;
      }
    };
  }, []);

  // Page title — updates whenever active session title changes
  const activeSessionTitle = useChatShellStore((s) => s.activeSessionTitle);
  useEffect(() => {
    document.title = activeSessionTitle ? `${activeSessionTitle} — RAGApp` : "RAGApp";
    return () => { document.title = "RAGApp"; };
  }, [activeSessionTitle]);

  // Auto-focus composer on mount
  useEffect(() => {
    if (!document.querySelector('[role="dialog"], [role="alertdialog"]')) {
      composerRef.current?.focus();
    }
  }, []);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    const atBottom = dist < 150;
    // Refs first so other effects firing in the same tick see fresh state.
    const wasAtBottom = isAtBottomRef.current;
    isAtBottomRef.current = atBottom;
    if (atBottom) {
      // Reaching the bottom resets the manual-scroll-up sentinel so
      // streaming auto-scroll resumes.
      userScrolledUpRef.current = false;
    } else if (wasAtBottom) {
      // User just scrolled up from a pinned position — hold auto-scroll.
      userScrolledUpRef.current = true;
    }
    setIsAtBottom(atBottom);
    setShowScrollButton(!atBottom);
  };

  const scrollToBottom = () => {
    // Explicit user request: reset the manual-scroll sentinel and pin.
    userScrolledUpRef.current = false;
    isAtBottomRef.current = true;
    setIsAtBottom(true);
    setShowScrollButton(false);
    scrollToBottomNow("smooth");
  };

  const handlePromptClick = (prompt: string) => {
    setInput(prompt);
    // Issue #991 review PRR-012: a programmatic input replacement must not
    // inherit a stale over-cap error from a prior edit-load (the new prompt
    // is short; the composer's change feedback re-fires on the next edit).
    useChatStore.getState().setInputError?.(null);
    setTimeout(() => composerRef.current?.focus(), 0);
  };

  // PRR-003 / issue #684 (T1-13-S2-06): let every just-interrupted turn's
  // background save settle before any server-side history revision, so the
  // truncate/fork below observes (or removes) those rows instead of racing
  // them. The single-slot store misses older in-flight saves (the newest save
  // overwrites the slot), so ALSO drain the all-in-flight registry — the
  // registry is absent in partial store mocks, where it degrades to none.
  const awaitPendingPersist = useCallback(async () => {
    const { pendingTurnPersist, pendingTurnPersists } = useChatStore.getState();
    const inFlight: Array<Promise<void>> = [...(pendingTurnPersists ?? [])];
    if (pendingTurnPersist) inFlight.push(pendingTurnPersist);
    if (inFlight.length === 0) return;
    try {
      await Promise.allSettled(inFlight);
    } catch {
      // Save failures are already surfaced on the message (UI-002).
    }
  }, []);

  // PRR-020: anchor the server truncate at the highest durable seq among the
  // KEPT rows instead of a local array index — a local index diverges from
  // server seq whenever a turn exists locally but was never persisted (empty
  // response, failed save, pre-token Stop's user-only save, or an older client
  // without lifecycle support), so a positional keep_count would delete the
  // wrong range and duplicate Q&A pairs after reload.
  const durableKeepSeq = (keptIds: string[], byId: Record<string, Message>): number => {
    let keepSeq = 0;
    for (const id of keptIds) {
      const seq = byId[id]?.seq;
      if (typeof seq === "number" && seq > keepSeq) keepSeq = seq;
    }
    return keepSeq;
  };

  // Issue #684 (T1-13-S-05): the highest server-issued seq this tab has
  // observed for the session — sent as the truncate's expected-tail
  // precondition so the server can refuse a stale view.
  // Issue #684 review (ABA): the precondition carries BOTH the observed
  // tail seq and the tail row's server id — per-session seq values are
  // MAX(seq)+1 and are reused after another writer truncates and resaves,
  // so the never-reused PRIMARY KEY is what the server can actually check.
  // Rows without a seq (never persisted locally) contribute nothing, exactly
  // like durableKeepSeq.
  const observedTail = (ids: string[], byId: Record<string, Message>): { seq: number; id: number } => {
    let tail = 0;
    let tailId = 0;
    for (const id of ids) {
      const row = byId[id];
      const seq = row?.seq;
      if (typeof seq === "number" && seq > tail) {
        tail = seq;
        const numericId = Number(row.id);
        tailId = Number.isFinite(numericId) ? numericId : 0;
      }
    }
    return { seq: tail, id: tailId };
  };

  // Issue #684 (T1-13-S-05): a 409 stale-view refusal converges this tab by
  // refetching the session (the shell's loaded-session guard never refetches
  // on its own). The activeChatId re-checks keep a concurrent session switch
  // from clobbering the new session's transcript; the toast fires only when
  // the reload actually happened.
  const reloadAfterStaleRefusal = useCallback(
    async (sessionId: string) => {
      if (useChatStore.getState().activeChatId !== sessionId) return;
      try {
        const detail = await getChatSession(parseInt(sessionId));
        if (useChatStore.getState().activeChatId !== sessionId) return;
        loadChat(sessionId, (detail.messages ?? []).map(mapSessionMessage), detail.vault_id);
        toast.info("Conversation changed elsewhere — reloaded the latest history.");
      } catch {
        toast.error("Couldn't update conversation history");
      }
    },
    [loadChat]
  );

  // Retry: find last user message, trim persisted history + store, call sendDirect
  const handleRetry = useCallback(async () => {
    // Issue #684 (T1-13-S-04): the in-flight ref is set synchronously, before
    // the first await, so a second click in the same task cannot double-fire
    // the truncate; the finally spans every post-set path so no early return
    // strands the guard.
    if (isStreaming || revisionInFlightRef.current) return;
    revisionInFlightRef.current = true;
    // Issue #991 review PRR-003(b) delta: raise the store's streaming flag
    // across the destructive window so a composer submit admitted during the
    // truncate→resend span is refused at handleSend's entry guard, rather
    // than winning sendingRef mid-revision and racing the row removal. The
    // flag is restored in the finally whenever this revision (not a real
    // send) still owns it.
    let revisionOwnsStreamingFlag = false;
    let dispatched = false;
    try {
      useChatStore.setState({ isStreaming: true });
      revisionOwnsStreamingFlag = true;
      await awaitPendingPersist();
      const { messageIds: ids, messagesById, activeChatId } = useChatStore.getState();
      let lastUserIdx = -1;
      for (let i = ids.length - 1; i >= 0; i--) {
        if (messagesById[ids[i]]?.role === "user") { lastUserIdx = i; break; }
      }
      if (lastUserIdx < 0) return;

      // Issue #991: validate against the AUTHORITATIVE server cap BEFORE
      // any destructive revision step — an over-cap persisted turn must
      // never lose its server history or local rows to a retry that cannot
      // send. Awaits cap readiness, so a pending settings fetch delays the
      // truncate, never skips the gate.
      const userContent = messagesById[ids[lastUserIdx]].content;
      const admission = await checkSendAdmissionAsync(userContent);
      if (!admission.ok) {
        toast.error(admission.message);
        return;
      }

      // Issue #991 review PRR-003(b): snapshot the transcript identity so a
      // submit already in flight when the revision started (its guard read
      // predates the raised flag) is detected after the truncate await —
      // this revision must not delete a concurrently admitted newer turn.
      const idsBeforeTruncate = ids.slice();

      // Issue #684 (T1-13-S-08): snapshot the rows this revision removes so
      // an admission-rejected replacement (which writes nothing server-side)
      // can restore them instead of losing the original Q&A.
      const restoreRows = activeChatId
        ? ids.slice(lastUserIdx).map((id) => messagesById[id])
        : undefined;

      // Trim the persisted history first so the server matches the local trim;
      // on failure bail out before touching the local transcript.
      if (activeChatId) {
        try {
          await truncateChatSession(
            parseInt(activeChatId),
            durableKeepSeq(ids.slice(0, lastUserIdx), messagesById),
            observedTail(ids, messagesById)
          );
        } catch (err) {
          // Issue #684 (T1-13-S-05): a stale-view refusal (409) converges this
          // tab from the server; any other failure keeps today's behavior.
          // Issue #1078: shape-tolerant status read — apiClient rejects with
          // a normalized Error whose status is top-level, so a single-tier
          // `response.status` read never saw the 409.
          if (httpStatusOf(err) === 409) {
            await reloadAfterStaleRefusal(activeChatId);
          } else {
            toast.error("Couldn't update conversation history");
          }
          return;
        }
      }

      // Issue #991 review PRR-003(b): post-truncate re-read — if a submit
      // that predates the raised flag was admitted while the truncate was in
      // flight, abort this revision. A foreign sendCore in flight is detected
      // via streamingMessageId (set only inside sendCore — this revision's
      // raised isStreaming flag does not set it); appended rows are caught by
      // the identity compare. The truncate has already removed the original
      // turn server-side, so re-append the restore rows (server-side) before
      // returning — the original Q&A survives reload.
      const postTruncate = useChatStore.getState();
      if (
        postTruncate.streamingMessageId !== null ||
        postTruncate.messageIds.join("\n") !== idsBeforeTruncate.join("\n")
      ) {
        if (restoreRows?.length && activeChatId) {
          try {
            const payload: AddMessageRequest[] = restoreRows.map((m) => ({
              role: m.role === "assistant" ? "assistant" : "user",
              content: typeof m.content === "string" ? m.content : "",
              ...restoredClarification(m),
            }));
            const saved = await addChatMessagesBatch(parseInt(activeChatId), payload);
            toast.error("Retry cancelled — a newer message was sent. Your original turn was kept.");
            // Server state reconciled; local rows are untouched by this
            // branch (the removal never ran), and the next reload refetches
            // the re-appended history.
            void saved;
          } catch (err) {
            console.error("Failed to re-append the cancelled revision's rows:", err);
            toast.error("Retry cancelled — a newer message was sent.");
          }
        } else {
          toast.error("Retry cancelled — a newer message was sent.");
        }
        return;
      }

      const history = ids.slice(0, lastUserIdx).map((id) => messagesById[id]);
      removeMessagesFrom(lastUserIdx);
      dispatched = true;
      // revisionDispatch tells sendDirect the raised streaming flag is this
      // revision's own window protection (not a foreign send) — the
      // synchronous guard above already proved no foreign send is in flight.
      sendDirect(
        userContent,
        history,
        restoreRows ? { restoreRows, revisionDispatch: true } : { revisionDispatch: true },
      );
    } finally {
      revisionInFlightRef.current = false;
      // Lower the raised flag only when no send owns it. A dispatched send,
      // or a foreign sendCore admitted during the window, hands ownership to
      // that send's terminal callbacks (which lower the flag themselves).
      // A cancel tripped by a NON-sendCore mutation — a prior retry's
      // restore appending rows mid-window — has no live owner, so nobody
      // else will lower the flag and this revision must.
      const liveOwner =
        dispatched || useChatStore.getState().streamingMessageId !== null;
      if (revisionOwnsStreamingFlag && !liveOwner) {
        useChatStore.setState({ isStreaming: false });
      }
    }
  }, [isStreaming, removeMessagesFrom, sendDirect, awaitPendingPersist, reloadAfterStaleRefusal]);

  // Edit: trim persisted history + store from message index, restore content to composer
  const handleEdit = useCallback(async (messageId: string, content: string) => {
    // Issue #684 (T1-13-S-04): synchronous in-flight guard, reset on every
    // post-set path (full-scope finally).
    if (isStreaming || revisionInFlightRef.current) return;
    revisionInFlightRef.current = true;
    try {
      await awaitPendingPersist();
      const { messageIds: ids, messagesById, activeChatId } = useChatStore.getState();
      const idx = ids.indexOf(messageId);
      if (idx < 0) return;
      if (activeChatId) {
        try {
          await truncateChatSession(
            parseInt(activeChatId),
            durableKeepSeq(ids.slice(0, idx), messagesById),
            observedTail(ids, messagesById)
          );
        } catch (err) {
          // Issue #684 (T1-13-S-05): a stale-view refusal reloads the session;
          // other failures keep today's behavior. Issue #1078: shape-tolerant
          // status read (same three-tier walk as the retry arm above).
          if (httpStatusOf(err) === 409) {
            await reloadAfterStaleRefusal(activeChatId);
          } else {
            toast.error("Couldn't update conversation history");
          }
          return;
        }
      }
      // Issue #573 (AC3): snapshot the pre-edit content keyed by transcript
      // slot ("<activeChatId>:<index>"). Editing truncates in place and the
      // re-sent message lands at the same index, so the slot key is stable and
      // the stepper can offer the pre-edit content as a sibling version — with
      // zero change to the fork/lineage data model. Re-editing while an older
      // version is displayed records that displayed text only if it is not
      // already a navigable snapshot, and always clears the display pointer:
      // the edit starts a new live lineage, so the re-sent message must render
      // as the live content, not the stale selected version. Slots at or after
      // the truncation point become stale (their indices will map to different
      // messages after the re-send), so they are dropped. Version-state
      // mutations run only after the server truncate has SUCCEEDED, so a
      // failed truncate leaves the version maps untouched (PRR-011).
      const slotKey = activeChatId ? `${activeChatId}:${idx}` : null;
      const editState = useChatStore.getState();
      // Issue #685: `content` is the DISPLAYED text (the row renders the
      // pointer-resolved snapshot), so this is the pre-#685 snapshotted value
      // whether or not a version pointer is set.
      const originalContent = content;
      if (slotKey) {
        const existingSnapshots = editState.messageEditVersions?.[slotKey] ?? [];
        const pointerWasSet = editState.activeEditVersion?.[slotKey] !== undefined;
        if (
          typeof originalContent === "string" &&
          originalContent.length > 0 &&
          !existingSnapshots.includes(originalContent)
        ) {
          recordEditVersion?.(slotKey, originalContent);
        }
        if (pointerWasSet) {
          setActiveEditVersion?.(slotKey, null);
        }
      }
      clearEditVersionsFrom?.(idx + 1);
      removeMessagesFrom(idx);
      setInput(content);
      // Issue #991: edit is the RECOVERY path for an over-cap persisted
      // turn — surface the bound feedback at load so the user knows to
      // shorten before resubmitting (the gated composer refuses the resend
      // otherwise). Nothing is lost: the content lives in the composer.
      const blocked = chatInputAdvisoryBlocked(content);
      if (blocked !== null) {
        useChatStore.getState().setInputError?.(blocked);
      }
      composerRef.current?.focus();
    } finally {
      revisionInFlightRef.current = false;
    }
  }, [isStreaming, removeMessagesFrom, setInput, awaitPendingPersist, recordEditVersion, setActiveEditVersion, clearEditVersionsFrom, reloadAfterStaleRefusal]);

  // Issue #573 (AC3) / #685 (TQ-sibling-batch-03-06): step the displayed
  // sibling version of an edited turn. DISPLAY-ONLY: stepping moves the
  // activeEditVersion pointer and NEVER writes the message's `content` — the
  // live content is what the send/retry/continue/suggestion paths serialize
  // as LLM history, and the row resolves the displayed snapshot at render
  // time from the pointer (see MessageRow). Invariants (shared with the
  // row-side resolution):
  //   * the snapshots list is COMPLETE once a pointer is set — stepping away
  //     from the live content freezes it as the latest snapshot exactly once;
  //   * while no pointer is set, the displayed list is snapshots plus the live
  //     content (deduped), and the live content IS the newest version;
  //   * stepping to the newest version clears the pointer so the row renders
  //     the live content again.
  const handleSelectEditVersion = useCallback(
    (messageId: string, index: number, liveContent: string) => {
      const state = useChatStore.getState();
      const { activeChatId, messageIds: ids } = state;
      const idx = ids.indexOf(messageId);
      if (!activeChatId || idx < 0) return;
      const slotKey = `${activeChatId}:${idx}`;
      const snapshots = state.messageEditVersions?.[slotKey] ?? [];
      const pointerSet = state.activeEditVersion?.[slotKey] !== undefined;
      const clamped = Math.min(Math.max(index, 0), Math.max(snapshots.length - 1, 0));

      if (!pointerSet) {
        // The live content is the implicit newest version.
        const liveIsSnapshot = snapshots[snapshots.length - 1] === liveContent;
        const liveIndex = liveIsSnapshot ? snapshots.length - 1 : snapshots.length;
        if (clamped === liveIndex) return; // already displaying the live version
        if (!liveIsSnapshot && liveContent.length > 0) {
          recordEditVersion?.(slotKey, liveContent); // freeze the edited text
        }
        setActiveEditVersion?.(slotKey, clamped);
        return;
      }

      // Pointer already set: the snapshots list is complete and authoritative.
      if (clamped === snapshots.length - 1) {
        // Returning to the newest version clears the pointer; the row renders
        // the live content again (the live content IS the newest snapshot —
        // it was frozen when the pointer was first set).
        setActiveEditVersion?.(slotKey, null);
        return;
      }
      setActiveEditVersion?.(slotKey, clamped);
    },
    [recordEditVersion, setActiveEditVersion]
  );

  // Issue #573 (AC2): continue a length-truncated response. The truncated
  // assistant content stays in the history as prior context (the model sees
  // its own partial answer as the previous turn) and the continuation
  // instruction rides as the new user message — the response resumes instead
  // of restarting.
  const handleContinue = useCallback(
    (messageId: string, _payload: { content: string }) => {
      if (isStreaming) return;
      const { messageIds: ids, messagesById } = useChatStore.getState();
      const idx = ids.indexOf(messageId);
      if (idx < 0) return;
      const history = ids.slice(0, idx + 1).map((id) => messagesById[id]);
      sendDirect("Continue the previous answer from exactly where it was cut off.", history);
    },
    [isStreaming, sendDirect]
  );

  // Issue #573 (AC1): follow-up suggestions for the newest completed
  // assistant turn, derived deterministically from the context that turn
  // already retrieved (its sources) plus the user's question — no new
  // retrieval call, no LLM call. Only the latest exchange is offered; older
  // turns keep a stable transcript on reload.
  const lastId = messageIds[messageIds.length - 1];
  const lastMessage = useChatStore((s) =>
    lastId === undefined ? undefined : s.messagesById?.[lastId]
  );
  const followUpSuggestions = useMemo(() => {
    if (isStreaming || !lastMessage || lastMessage.role !== "assistant") return [];
    if (lastMessage.status && lastMessage.status !== "complete") return [];
    if (lastMessage.error) return [];
    // Malformed/foreign source entries (adversarial inputs) must not break
    // the transcript — only well-formed string filenames become topics.
    const titles = (lastMessage.sources ?? [])
      .filter((s): s is NonNullable<typeof s> => s != null && typeof s === "object")
      .map((s) => (typeof s.filename === "string" ? s.filename : ""))
      .filter((t) => t.length > 0)
      .slice(0, 3);
    // Issue #1153 AC6: the topic derives from the ASSISTANT ANSWER
    // (lastMessage.content) — what the turn established — not from the
    // user question that prompted it.
    const assistantAnswer =
      typeof lastMessage.content === "string" ? lastMessage.content : "";
    return deriveFollowUps(assistantAnswer, titles);
  }, [isStreaming, lastMessage]);

  const handleSuggestionSelect = useCallback(
    (suggestion: string) => {
      const { messageIds: ids, messagesById } = useChatStore.getState();
      const history = ids.map((id) => messagesById[id]);
      sendDirect(suggestion, history);
    },
    [sendDirect]
  );

  // Fork
  const handleFork = useCallback(async (messageId: string) => {
    // Issue #684 (T1-13-S-04): the guard is set BEFORE the pending-save await
    // (base set it only after, so a double-click during that await
    // double-fired the fork); the finally spans every post-set path.
    if (isForkingRef.current) return;
    const { activeChatId } = useChatStore.getState();
    if (!activeChatId) return;
    isForkingRef.current = true;
    setIsForking(true);
    try {
      await awaitPendingPersist();
      const { messageIds: ids, messagesById } = useChatStore.getState();
      const msgIndex = ids.indexOf(messageId);
      if (msgIndex < 0) return;

      // Issue #684 (T1-13-K-02): anchor the copy on the highest durable seq up
      // to and including the clicked message — a local positional index
      // diverges from the server's rows whenever a turn exists locally but was
      // never persisted, slicing the wrong rows or 400ing out of bounds.
      const throughSeq = durableKeepSeq(ids.slice(0, msgIndex + 1), messagesById);
      if (throughSeq < 1) {
        // Nothing durable to fork yet — refuse locally, no server call.
        toast.warning("Fork returned no messages — staying on the current session.");
        return;
      }
      const forked = await forkChatSession(parseInt(activeChatId), { through_seq: throughSeq });
      if (!forked.messages?.length) {
        toast.warning("Fork returned no messages — staying on the current session.");
        return;
      }
      const forkMessages = forked.messages.map(mapSessionMessage);
      // Issue #1153 AC5: the fork inherits the source session's stored vault
      // scope — bind it so follow-ups in the forked session use it.
      loadChat(String(forked.id), forkMessages, forked.vault_id);
      await refreshHistory();
      navigate(`/chat/${forked.id}`);
    } catch (err) {
      console.error("Fork failed:", err);
      toast.error("Failed to branch conversation. Please try again.");
    } finally {
      isForkingRef.current = false;
      setIsForking(false);
    }
  }, [loadChat, refreshHistory, navigate, awaitPendingPersist]);

  const handleFeedback = useCallback((messageId: string, feedback: "up" | "down" | null) => {
    updateMessage(messageId, { feedback });
  }, [updateMessage]);

  return (
    <div className={cn("flex h-full flex-col", className)}>
      {/* Message list */}
      <div className="relative flex-1 min-h-0 overflow-hidden">
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          className="h-full overflow-y-auto scroll-smooth chat-scrollbar"
          aria-label="Chat messages"
          role="log"
          aria-live="polite"
          aria-relevant="additions"
        >
          {/* Width-constrained column */}
          <div className="mx-auto w-full max-w-[760px] px-2 sm:px-4">
            {messageIds.length === 0 ? (
              <EmptyTranscript
                onPromptClick={handlePromptClick}
                hasIndexedDocs={hasIndexedDocs}
                showChooseVaultState={showChooseVaultState}
                onNavigateToDocuments={() => navigate("/documents")}
                vaultName={activeVault?.name ?? null}
                documentCount={activeVault?.file_count}
              />
            ) : (
              <div className="py-2">
                {messageIds.map((msgId, idx) => (
                  <div key={msgId} data-message-id={msgId}>
                    <MessageRow
                      messageId={msgId}
                      isLast={idx === messageIds.length - 1}
                      isStreaming={isStreaming}
                      streamingMessageId={streamingMessageId}
                      userInitial={userInitial}
                      activeSessionId={activeSessionId}
                      showDebug={showDebug}
                      highlightedId={highlightedMessageId}
                      currentStage={currentStage}
                      onRetry={handleRetry}
                      onEdit={handleEdit}
                      onFork={isForking ? undefined : handleFork}
                      onFeedback={handleFeedback}
                      onContinue={handleContinue}
                      editSlotIndex={idx}
                      onSelectEditVersion={handleSelectEditVersion}
                    />
                  </div>
                ))}
                {/* Issue #573 (AC1): suggested next questions after the newest
                    completed assistant turn. */}
                {followUpSuggestions.length > 0 && (
                  <FollowUpSuggestions
                    suggestions={followUpSuggestions}
                    onSelect={handleSuggestionSelect}
                  />
                )}
              </div>
            )}
          </div>
        </div>

        {/* Scroll to bottom button */}
        <AnimatePresence>
          {showScrollButton && (
            <motion.div
              initial={{ opacity: 0, scale: 0.85 }}
              animate={{ opacity: 1, scale: 1 }}
              exit={{ opacity: 0, scale: 0.85 }}
              transition={{ duration: 0.12 }}
              className="absolute bottom-4 left-1/2 -translate-x-1/2"
            >
              <Button
                variant="secondary"
                size="sm"
                onClick={scrollToBottom}
                className="h-8 gap-1.5 rounded-full px-3 shadow-lg border border-border"
                aria-label="Scroll to bottom"
              >
                <ArrowDown className="h-3.5 w-3.5" />
                <span className="text-xs">New messages</span>
              </Button>
            </motion.div>
          )}
        </AnimatePresence>
      </div>

      {/* Composer */}
      <div className="border-t border-border bg-background/80 backdrop-blur-xs p-3 sm:p-4">
        <div className="mx-auto w-full max-w-[760px]">
          <Composer
            onSend={handleSend}
            onStop={handleStop}
            isStreaming={isStreaming}
            inputRef={composerRef}
          />
        </div>
      </div>
    </div>
  );
}

// Export for external consumption
export { Composer };
export type { TranscriptPaneProps };
