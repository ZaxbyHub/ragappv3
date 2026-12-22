import { useEffect, useState, useCallback, useRef } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { cn } from "@/lib/utils";
import { getChatSession } from "@/lib/api";
import { mapSessionMessage, memoryDisplayContent } from "@/lib/chatMessageMapper";
import { useChatShellStore } from "@/stores/useChatShellStore";
import { getMaxRightPaneWidth, isWideEvidenceViewport } from "@/stores/evidenceViewport";
import { useChatMessages, useChatStore, type Message } from "@/stores/useChatStore";
import { useChatModeStore } from "@/stores/useChatModeStore";
import { useTestMode } from "@/fixtures/TestModeContext";
import { mockChatMessages } from "@/fixtures/chat";
import { SessionRail } from "@/components/chat/SessionRail";
import { GeneralChatLaunch } from "@/components/chat/GeneralChatLaunch";
import { TranscriptPane } from "@/components/chat/TranscriptPane";
import { RightPane } from "@/components/chat/RightPane";
import { ShareAction } from "@/components/chat/ShareAction";
import { VaultSelector } from "@/components/vault/VaultSelector";
import { PageTitleHeader } from "@/components/layout/PageTitleHeader";
import { Button } from "@/components/ui/button";
// The keyboard-shortcuts surface ("?" listener + dialog) moved to the app
// shell in MainAppShell (issue #775) — see App.tsx AppShortcutsMount.
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { ErrorState } from "@/components/shared/ErrorState";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
  SheetDescription,
} from "@/components/ui/sheet";
import { PanelLeft, PanelRight, Download, AlertTriangle } from "lucide-react";

function useIsMobile(breakpoint = 768) {
  const [isMobile, setIsMobile] = useState(
    typeof window !== "undefined" ? window.innerWidth < breakpoint : false
  );
  useEffect(() => {
    const mq = window.matchMedia(`(max-width: ${breakpoint - 1}px)`);
    const handler = (e: MediaQueryListEvent) => setIsMobile(e.matches);
    mq.addEventListener("change", handler);
    setIsMobile(mq.matches);
    return () => mq.removeEventListener("change", handler);
  }, [breakpoint]);
  return isMobile;
}

// Store transitions must be observed synchronously: React may batch the entire stream.
type ChatSnapshot = ReturnType<typeof useChatStore.getState>;
type PendingPreview = {
  id: string;
  session: string | null;
  turnId: string | undefined;
  selectedSource: ReturnType<typeof useChatShellStore.getState>["selectedEvidenceSource"];
  selectedMessage: string | null;
  selectedTab: ReturnType<typeof useChatShellStore.getState>["activeRightTab"];
};
function createPreviewObserver() {
  let pendingPreview: PendingPreview | null = null;
  return (state: ChatSnapshot) => {
    if (pendingPreview && pendingPreview.session !== state.activeChatId) pendingPreview = null;
    if (state.isStreaming) {
      const id = state.streamingMessageId;
      if (!id) return;
      const turnId = state.messagesById[id]?.turnId;
      if (pendingPreview?.id === id && pendingPreview.session === state.activeChatId) return;
      if (turnId && pendingPreview?.turnId === turnId && pendingPreview.session === state.activeChatId) {
        pendingPreview.id = id;
        return;
      }
      const shell = useChatShellStore.getState();
      pendingPreview = {
        id, turnId, session: state.activeChatId,
        selectedSource: shell.selectedEvidenceSource,
        selectedMessage: shell.selectedEvidenceMessageId,
        selectedTab: shell.activeRightTab,
      };
      return;
    }
    const pending = pendingPreview;
    if (!pending) return;
    const completed = state.messagesById[pending.id] ?? (pending.turnId
      ? state.messageIds.map((id) => state.messagesById[id]).find((message) => message?.role === "assistant" && message.turnId === pending.turnId)
      : undefined);
    if (completed?.role !== "assistant" || completed.status !== "complete" || !completed.sources?.[0]) {
      pendingPreview = null;
      return;
    }
    pendingPreview = null;
    const shell = useChatShellStore.getState();
    if (!isWideEvidenceViewport() || !shell.rightPaneOpen ||
        shell.selectedEvidenceSource !== pending.selectedSource ||
        shell.selectedEvidenceMessageId !== pending.selectedMessage ||
        shell.activeRightTab !== pending.selectedTab) return;
    shell.setSelectedEvidenceSource(completed.sources[0]);
    shell.setSelectedEvidenceMessageId(completed.id);
    shell.setActiveRightTab("preview");
    shell.openRightPane();
  };
}

export default function ChatShell() {
  const testMode = useTestMode();
  const { sessionId } = useParams<{ sessionId?: string }>();
  const {
    sessionRailOpen,
    rightPaneOpen,
    rightPaneWidth,
    sessionRailWidth,
    activeSessionId,
    activeSessionTitle,
    toggleSessionRail,
    toggleRightPane,
    setRightPaneWidth,
    setSessionRailWidth,
    setActiveSessionId,
    closeRightPane,
    setRightPaneOpenByUser,
    evidenceReturnFocusId,
    setEvidenceSheetOpen,
  } = useChatShellStore();

  const isMobile = useIsMobile();
  // Issue #685: newChat action subscribed via a selector (stable zustand
  // reference) instead of useChatStore.getState() in the effect — existing
  // suites mock the store as a bare selector fn without getState, and the
  // no-session branch now needs this action on every re-run. Optional-chained
  // for partial store mocks (repo convention).
  const newChatAction = useChatStore((s) => s.newChat);
  // Deep link (issue #514 AC-23): DocumentDetailPage routes here with
  // ?document_ids=<id> AND sets the scope through the chat-mode store. The
  // store is the source of truth at send time, so on a HARD refresh (store
  // empty) this restores the scope from the URL. Runs once on mount; never
  // overrides a scope that already exists (the store always wins).
  const [searchParams] = useSearchParams();
  const setScopeDocumentIds = useChatModeStore((s) => s.setScopeDocumentIds);
  const scopeDocumentIds = useChatModeStore((s) => s.scopeDocumentIds);
  const deepLinkDocumentIds = searchParams.get("document_ids");
  useEffect(() => {
    if (scopeDocumentIds != null || deepLinkDocumentIds == null) return;
    const parsed = deepLinkDocumentIds
      .split(",")
      .map((t) => Number.parseInt(t.trim(), 10))
      .filter((n) => Number.isFinite(n) && n > 0)
      .slice(0, 100);
    if (parsed.length > 0) setScopeDocumentIds(parsed);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  // Gate right-pane bottom Sheets on sub-lg viewports. Radix's SheetPortal mounts
  // its overlay to document.body, so the `lg:hidden` on SheetContent alone does
  // NOT suppress the fixed inset-0 bg-black/40 overlay — it would dim the whole
  // desktop layout whenever rightPaneOpen flips true on lg+ widths.
  const isBelowLg = useIsMobile(1024);

  // Issue #771 (UI-ENH-05 stage 2): the below-lg evidence sheet gains a
  // peek<->full snap point. sheetExpanded defaults to peek (the #689
  // contract); it resets on EVERY open/close/breakpoint transition — this
  // effect runs on rightPaneOpen and isBelowLg flips in EITHER direction, so
  // a reopened sheet always starts at peek even when a late snap commit from
  // the previous gesture landed after the close reset (PRR-009: the pointer
  // handler stays live through the ~300ms Radix exit animation). Only state
  // is reset here — the gesture/suppress refs clear at their own lifecycle
  // sites (pointerdown/pointerup/cancel), which keeps the
  // react-hooks/immutability rule (delta review R1: lint regression) clean.
  const [sheetExpanded, setSheetExpanded] = useState(false);
  useEffect(() => {
    setSheetExpanded(false);
  }, [rightPaneOpen, isBelowLg]);

  // Issue #1256: while the below-lg evidence sheet is open (either snap) the
  // Activity tray stays behind it at its floor anchor instead of riding up
  // with the composer; publish that state for the tray. Cleared when the
  // sheet closes, the viewport reaches lg, or ChatShell unmounts.
  // Optional-chained for partial store mocks (repo convention).
  const evidenceSheetOpen = isBelowLg && rightPaneOpen;
  useEffect(() => {
    if (!evidenceSheetOpen) return;
    setEvidenceSheetOpen?.(true);
    return () => setEvidenceSheetOpen?.(false);
  }, [evidenceSheetOpen, setEvidenceSheetOpen]);

  // Drag gesture lifecycle (plan-critic R1+R3, review PRR-009/015): the
  // handle carries touch-action none so the browser never converts a handle
  // drag into a native pan (pointercancel); the snap commits ONLY on a
  // completed pointerup past a 25%-of-viewport threshold WHILE the pane is
  // still open (a late pointerup after a mid-gesture close must not
  // resurrect expanded state); pointercancel and unexpected
  // lostpointercapture abort and clean up WITHOUT snapping; a second
  // pointerdown while a gesture is live is ignored so the first gesture's
  // lifecycle stays owned by its own pointerId.
  const sheetGestureRef = useRef<{ active: boolean; startY: number; pointerId: number }>({ active: false, startY: 0, pointerId: -1 });
  // A completed MOUSE drag ends with pointerup on the handle, which the
  // browser also reports as a click; without suppression that click toggles
  // the just-applied snap straight back. Touch/pen drags produce no trailing
  // click in Chromium, so the flag is mouse-only: arming it for touch left
  // it stranded (no click ever consumed it) and swallowed the next KEYBOARD
  // activation (review PRR-006).
  const sheetSuppressClickRef = useRef(false);
  const handleSheetHandlePointerDown = (event: React.PointerEvent<HTMLButtonElement>) => {
    if (event.pointerType === "mouse" && event.button !== 0) return;
    // PRR-015: a second concurrent pointerdown must not orphan the live
    // gesture — ignore it and let the first pointerId own the lifecycle.
    if (sheetGestureRef.current.active) return;
    // Clear at gesture start: a completed mouse drag arms the flag and its
    // trailing click consumes it; nothing else may inherit it.
    sheetSuppressClickRef.current = false;
    sheetGestureRef.current = { active: true, startY: event.clientY, pointerId: event.pointerId };
    try { event.currentTarget.setPointerCapture(event.pointerId); } catch { /* capture is best-effort */ }
  };
  const handleSheetHandlePointerUp = (event: React.PointerEvent<HTMLButtonElement>) => {
    const gesture = sheetGestureRef.current;
    if (!gesture.active || gesture.pointerId !== event.pointerId) return;
    sheetGestureRef.current = { active: false, startY: 0, pointerId: -1 };
    // PRR-009: the pane may have closed mid-gesture (Escape / outside tap
    // during the Radix exit window). A commit against a closed pane would
    // strand expanded state that the reopen reset then has to clean up —
    // and before that reopen the sheet renders at the wrong height. Drop
    // the gesture instead.
    if (!rightPaneOpen || !isBelowLg) {
      try { event.currentTarget.releasePointerCapture(event.pointerId); } catch { /* already released */ }
      return;
    }
    try { event.currentTarget.releasePointerCapture(event.pointerId); } catch { /* already released */ }
    const dy = gesture.startY - event.clientY; // positive = dragged upward
    if (Math.abs(dy) >= 8 && event.pointerType === "mouse") sheetSuppressClickRef.current = true;
    const threshold = window.innerHeight * 0.25;
    if (dy >= threshold) setSheetExpanded(true);
    else if (-dy >= threshold) setSheetExpanded(false);
  };
  const abortSheetGesture = (event: React.PointerEvent<HTMLButtonElement>) => {
    const gesture = sheetGestureRef.current;
    if (!gesture.active || gesture.pointerId !== event.pointerId) return;
    sheetGestureRef.current = { active: false, startY: 0, pointerId: -1 };
  };
  // Fallback focus target when the evidence pane closes without a citation
  // chip to return to (issue #508 / PRODUCT-ENH-10).
  const rightPaneToggleRef = useRef<HTMLButtonElement>(null);
  const messages = useChatMessages();
  const [maxRightPaneWidth, setMaxRightPaneWidth] = useState(getMaxRightPaneWidth);
  useEffect(() => {
    if (typeof useChatStore.subscribe !== "function" || typeof useChatStore.getState !== "function") return;
    const observePreview = createPreviewObserver();
    const unsubscribe = useChatStore.subscribe(observePreview);
    observePreview(useChatStore.getState());
    return unsubscribe;
  }, []);
  useEffect(() => {
    let wasWide = isWideEvidenceViewport();
    const clampWidth = () => {
      const wide = isWideEvidenceViewport();
      const maxWidth = getMaxRightPaneWidth();
      setMaxRightPaneWidth(maxWidth);
      const {
        rightPaneWidth, rightPaneUserPreference, setRightPaneWidth: clamp,
        openRightPane: open, closeRightPane: close,
      } = useChatShellStore.getState();
      if (wide !== wasWide && rightPaneUserPreference == null) {
        if (wide) {
          clamp(Math.round(window.innerWidth * 0.3));
          open();
        } else {
          close();
        }
      }
      wasWide = wide;
      if (rightPaneWidth > maxWidth) clamp(rightPaneWidth);
    };
    window.addEventListener("resize", clampWidth);
    return () => window.removeEventListener("resize", clampWidth);
  }, []);
  // Mobile Sheet uses its own state, toggled by the same button
  const [mobileSheetOpen, setMobileSheetOpen] = useState(false);
  type ResizeCleanup = (commitPending: boolean) => void;
  const activeResizeCleanupRef = useRef<ResizeCleanup | null>(null);

  const beginResizeGesture = useCallback(
    (
      mode: "mouse" | "touch",
      startWidth: number,
      widthFromClientX: (clientX: number) => number,
      applyWidth: (width: number) => void
    ) => {
      activeResizeCleanupRef.current?.(false);

      const originalCursor = document.body.style.cursor;
      const originalUserSelect = document.body.style.userSelect;
      let active = true;
      let pendingWidth = startWidth;
      let frame: number | null = null;

      const scheduleWidth = (clientX: number) => {
        if (!active) return;
        pendingWidth = widthFromClientX(clientX);
        if (frame !== null) return;
        frame = window.requestAnimationFrame(() => {
          if (!active || activeResizeCleanupRef.current !== cleanup) return;
          frame = null;
          applyWidth(pendingWidth);
        });
      };

      const onMouseMove = (moveEvent: MouseEvent) => {
        scheduleWidth(moveEvent.clientX);
      };
      const onMouseUp = () => cleanup(true);
      const onTouchMove = (moveEvent: TouchEvent) => {
        if (moveEvent.touches.length !== 1) {
          cleanup(false);
          return;
        }
        moveEvent.preventDefault();
        scheduleWidth(moveEvent.touches[0].clientX);
      };
      const onTouchEnd = () => cleanup(true);
      const onTouchCancel = () => cleanup(false);
      const onBlur = () => cleanup(false);

      function cleanup(commitPending: boolean) {
        if (!active) return;
        active = false;
        const ownsLifecycle = activeResizeCleanupRef.current === cleanup;

        if (mode === "mouse") {
          document.removeEventListener("mousemove", onMouseMove);
          document.removeEventListener("mouseup", onMouseUp);
        } else {
          document.removeEventListener("touchmove", onTouchMove);
          document.removeEventListener("touchend", onTouchEnd);
          document.removeEventListener("touchcancel", onTouchCancel);
        }
        window.removeEventListener("blur", onBlur);

        if (frame !== null) {
          window.cancelAnimationFrame(frame);
          frame = null;
          if (commitPending) applyWidth(pendingWidth);
        }

        if (ownsLifecycle) {
          document.body.style.cursor = originalCursor;
          document.body.style.userSelect = originalUserSelect;
          activeResizeCleanupRef.current = null;
        }
      }

      activeResizeCleanupRef.current = cleanup;
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";
      window.addEventListener("blur", onBlur);
      if (mode === "mouse") {
        document.addEventListener("mousemove", onMouseMove);
        document.addEventListener("mouseup", onMouseUp);
      } else {
        document.addEventListener("touchmove", onTouchMove, { passive: false });
        document.addEventListener("touchend", onTouchEnd);
        document.addEventListener("touchcancel", onTouchCancel);
      }
    },
    []
  );

  useEffect(
    () => () => {
      activeResizeCleanupRef.current?.(false);
    },
    []
  );

  const handleExportChat = useCallback(() => {
    if (messages.length === 0) return;

    const chatText = messages
      .map((m) => `### ${m.role === "user" ? "User" : "Assistant"}\n\n${m.content}`)
      .join("\n\n---\n\n");

    // Build evidence appendices for assistant messages that have citations.
    const appendices: string[] = [];
    messages.forEach((m, idx) => {
      if (m.role !== "assistant") return;
      const msgLabel = `Message ${idx + 1}`;
      const wikiLines: string[] = [];
      const srcLines: string[] = [];
      const memLines: string[] = [];

      (m.wikiRefs ?? []).forEach((w) => {
        wikiLines.push(`[${w.wiki_label}] ${w.title} (${w.page_type ?? "wiki"}) — ${w.claim_text ?? w.excerpt ?? ""}`);
      });
      (m.sources ?? []).forEach((s) => {
        srcLines.push(`[${s.source_label ?? "S?"}] ${s.filename}${s.section ? ` § ${s.section}` : ""}`);
      });
      (m.memoriesUsed ?? []).forEach((mem) => {
        memLines.push(`[${mem.memory_label}] ${memoryDisplayContent(mem).slice(0, 200)}`);
      });

      if (wikiLines.length + srcLines.length + memLines.length === 0) return;
      const parts: string[] = [`#### ${msgLabel} — Evidence`];
      if (wikiLines.length) parts.push("**Wiki [W#]:**\n" + wikiLines.join("\n"));
      if (srcLines.length) parts.push("**Documents [S#]:**\n" + srcLines.join("\n"));
      if (memLines.length) parts.push("**Memories [M#]:**\n" + memLines.join("\n"));
      appendices.push(parts.join("\n\n"));
    });

    const fullText = appendices.length
      ? `${chatText}\n\n---\n\n## Evidence Appendix\n\n${appendices.join("\n\n---\n\n")}`
      : chatText;

    const blob = new Blob([fullText], { type: "text/markdown" });
    const url = URL.createObjectURL(blob);
    try {
      const link = document.createElement("a");
      link.href = url;
      link.download = `chat-${new Date().toISOString().slice(0, 10)}.md`;
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      setTimeout(() => {
        if (document.body.contains(link)) document.body.removeChild(link);
        URL.revokeObjectURL(url);
      }, 100);
    } catch {
      URL.revokeObjectURL(url);
    }
  }, [messages]);

  const handleToggleSessionRail = () => {
    if (isMobile) {
      setMobileSheetOpen((prev) => !prev);
    } else {
      toggleSessionRail();
    }
  };

  // Sync URL sessionId → shell store activeSessionId
  useEffect(() => {
    if (sessionId && sessionId !== activeSessionId) {
      setActiveSessionId(sessionId);
    } else if (!sessionId && activeSessionId) {
      setActiveSessionId(null);
    }
  }, [sessionId, activeSessionId, setActiveSessionId]);

  // RT-04 fix: Load session messages when sessionId changes
  const loadedSessionRef = useRef<string | null>(null);
  // Monotonic token for in-flight transcript loads so a stale fetch can never
  // overwrite a newer selection's transcript.
  const loadSeqRef = useRef(0);
  // Issue #685 (T1-13-S-03): a failed session load must be visible and
  // retryable. loadAttempt bumps to re-run the effect for a retry; the error
  // is cleared at the top of every effect run so no stale banner survives a
  // transition (new chat, first-send early return, another selection).
  const [sessionLoadError, setSessionLoadError] = useState<string | null>(null);
  const [loadAttempt, setLoadAttempt] = useState(0);
  // Issue #685 (T1-13-S2-02): bind a session created by the first send across
  // all three identity mirrors — the chat store write happens in the hook;
  // this callback adds the shell's activeSessionId and the /chat/:id URL
  // (replace, so no extra history entry). Stable identity keeps the send
  // pipeline's memoization intact (#616).
  const navigate = useNavigate();
  const handleSessionCreated = useCallback(
    (id: string) => {
      useChatShellStore.getState().setActiveSessionId(id);
      navigate(`/chat/${id}`, { replace: true });
    },
    [navigate]
  );
  useEffect(() => {
    // Issue #685 (external review F-003): the already-loading fast path runs
    // BEFORE the token bump — a re-run for the exact session whose fetch is
    // in flight must not discard that fetch (StrictMode's dev double-mount
    // would otherwise blank the transcript). Every OTHER re-run still bumps,
    // so a fetch superseded by a newer selection or by New chat is dropped.
    if (sessionId && sessionId === loadedSessionRef.current) return;
    // Issue #685 (T1-13-S-02): invalidate ANY in-flight load on every other
    // re-run — navigating back to a store-held session (or to New chat) must
    // drop a still-pending fetch for another session, not just a fetch
    // superseded by a newer fetch.
    const seq = ++loadSeqRef.current;
    setSessionLoadError(null);
    if (!sessionId) {
      // Clear the marker so a delete-then-undo refetch of the same id re-runs
      // coherently instead of being skipped as "already loaded".
      loadedSessionRef.current = null;
      // New chat: evidence selection belongs to the previous session.
      useChatShellStore.getState().resetEvidenceSelection();
      // Issue #685 invariant: URL, shell id and chat-store id name ONE
      // session — the new-chat URL holds no session, so neither does the
      // chat store (sends from /chat create a fresh session instead of
      // silently appending to the previously active one).
      newChatAction?.();
      return;
    }
    // Don't reload if we already have messages for this session
    const { activeChatId } = useChatStore.getState();
    if (activeChatId === sessionId) {
      loadedSessionRef.current = sessionId;
      return;
    }
    // Switching to a DIFFERENT session: drop the old session's evidence
    // selection (jump anchor + focus target) before the new transcript loads.
    // Same-id loads and clearMessages never reach this line.
    useChatShellStore.getState().resetEvidenceSelection();
    loadedSessionRef.current = sessionId;
    (async () => {
      try {
        if (testMode) {
          useChatStore.getState().loadChat(sessionId, mockChatMessages);
          return;
        }
        const detail = await getChatSession(parseInt(sessionId));
        if (seq !== loadSeqRef.current) return; // a newer selection superseded this fetch (UI-001)
        const loadedMessages: Message[] = (detail.messages ?? []).map(mapSessionMessage);
        // Issue #1153 AC5: bind the session's STORED vault scope atomically
        // with the messages — follow-up sends use it, not the global selector.
        useChatStore.getState().loadChat(sessionId, loadedMessages, detail.vault_id);
      } catch (err) {
        // A superseded failure is as stale as a superseded success: it must
        // not clobber the newer selection's state.
        if (seq !== loadSeqRef.current) return;
        console.error("Failed to load chat session:", err);
        // Issue #685 (T1-13-S-03): surface the failure with a retry, and
        // leave no previously-active session as the silent send target —
        // the next send creates a fresh session instead of streaming into
        // the session the URL no longer names.
        loadedSessionRef.current = null; // allow the Retry to re-fetch
        setSessionLoadError(
          "Couldn't load this chat session. It may have been deleted or the server is unreachable."
        );
        newChatAction?.();
      }
    })();
  }, [sessionId, testMode, loadAttempt, newChatAction]);

  // UI-037: the mobile Sheet is only mounted on mobile viewports, so its
  // controlled open state cannot silently re-open the sheet when the viewport
  // returns to mobile after the sheet was left open.
  useEffect(() => {
    if (!isMobile) setMobileSheetOpen(false);
  }, [isMobile]);

  // PRODUCT-ENH-10 (issue #508): Escape closes the evidence pane (desktop
  // aside or mobile drawer) and restores focus — AFTER the close, via rAF
  // so the DOM is stable — to the citation chip that opened it, falling
  // back to the pane toggle button. Shared by both close paths: the
  // window-level listener below (desktop aside) and the mobile sheet's
  // onEscapeKeyDown (Radix's DismissableLayer consumes Escape at
  // document-capture with preventDefault(), so the window-level handler
  // stands down whenever the Radix sheet is mounted — the sheet must
  // close and restore focus itself; issue #1060).
  const closePaneAndRestoreFocus = useCallback(() => {
    if (setRightPaneOpenByUser) setRightPaneOpenByUser(false);
    else closeRightPane();
    requestAnimationFrame(() => {
      const chip = evidenceReturnFocusId
        ? document.querySelector(`[data-citation-chip-message="${evidenceReturnFocusId}"]`)
        : null;
      if (chip instanceof HTMLElement) {
        chip.focus();
      } else {
        rightPaneToggleRef.current?.focus();
      }
    });
  }, [closeRightPane, evidenceReturnFocusId, setRightPaneOpenByUser]);

  useEffect(() => {
    if (!rightPaneOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      // Defer to handlers that already consumed Escape (e.g. SessionRail's
      // rename input preventDefaults so the window-level listeners stand down).
      if (event.defaultPrevented) return;
      closePaneAndRestoreFocus();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [rightPaneOpen, closePaneAndRestoreFocus]);

  const handleResizeStart = (e: React.MouseEvent) => {
    e.preventDefault();
    const startX = e.clientX;
    const startWidth = rightPaneWidth;
    beginResizeGesture(
      "mouse",
      startWidth,
      (clientX) => Math.max(320, Math.min(getMaxRightPaneWidth(), startWidth + startX - clientX)),
      setRightPaneWidth
    );
  };

  const handleSessionRailResizeStart = (e: React.MouseEvent) => {
    e.preventDefault();
    const startX = e.clientX;
    const startWidth = sessionRailWidth;
    beginResizeGesture(
      "mouse",
      startWidth,
      (clientX) => Math.max(240, Math.min(400, startWidth + clientX - startX)),
      setSessionRailWidth
    );
  };

  // Keyboard resize step (px) — single grid unit. The store setters clamp
  // the final value to the legal range (useChatShellStore:95-96), so we
  // don't re-implement clamping here.
  const KEYBOARD_RESIZE_STEP = 16;

  // Keyboard parity for the session-rail resize handle. Drag-consistent
  // direction: ArrowRight grows the rail (matches onMouseMove sign at
  // line 224: delta = clientX - startX). WCAG 2.1.1 (Keyboard).
  const handleSessionRailKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowRight") {
      e.preventDefault();
      setSessionRailWidth(sessionRailWidth + KEYBOARD_RESIZE_STEP);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      setSessionRailWidth(sessionRailWidth - KEYBOARD_RESIZE_STEP);
    }
  };

  // Keyboard parity for the right-pane resize handle. Drag-consistent
  // direction: ArrowLeft grows the pane (matches onMouseMove sign at
  // line 190: delta = startX - clientX, drag-left = wider).
  const handleResizeKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      setRightPaneWidth(rightPaneWidth + KEYBOARD_RESIZE_STEP);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      setRightPaneWidth(rightPaneWidth - KEYBOARD_RESIZE_STEP);
    }
  };

  // Touch-drag parity for the session-rail resize handle. Document-level
  // touchmove/touchend listeners are attached with { passive: false } so
  // preventDefault actually suppresses page scroll (React 17+ attaches
  // onTouchStart as a passive root listener, so e.preventDefault() inside
  // the React handler is a no-op — the suppression has to happen on the
  // document listener). removeEventListener needs no options: per the DOM
  // spec, listener identity is (type, callback, capture) only.
  const handleSessionRailTouchStart = (e: React.TouchEvent) => {
    if (e.touches.length !== 1) {
      activeResizeCleanupRef.current?.(false);
      return;
    }
    const startX = e.touches[0].clientX;
    const startWidth = sessionRailWidth;
    beginResizeGesture(
      "touch",
      startWidth,
      (clientX) => Math.max(240, Math.min(400, startWidth + clientX - startX)),
      setSessionRailWidth
    );
  };

  // Touch-drag parity for the right-pane resize handle (sign matches the
  // mouse handler at line 190: delta = startX - clientX).
  const handleResizeTouchStart = (e: React.TouchEvent) => {
    if (e.touches.length !== 1) {
      activeResizeCleanupRef.current?.(false);
      return;
    }
    const startX = e.touches[0].clientX;
    const startWidth = rightPaneWidth;
    beginResizeGesture(
      "touch",
      startWidth,
      (clientX) => Math.max(320, Math.min(getMaxRightPaneWidth(), startWidth + startX - clientX)),
      setRightPaneWidth
    );
  };

  // Per-pane ErrorBoundary fallbacks — FR-017: isolate pane failures
  // SC-046: Retry resets the ErrorBoundary state (pane remount) instead of full page reload.
  const sessionsFallback = (reset: () => void) => (
    <div className="flex flex-col items-center justify-center min-h-[50vh] p-8">
      <div className="w-full max-w-md">
        <ErrorState
          title="Sessions error"
          description="The sessions panel encountered a problem. Try again to restore it."
          action={{ label: "Retry", onClick: reset }}
        />
      </div>
    </div>
  );

  const transcriptFallback = (reset: () => void) => (
    <div className="flex flex-col items-center justify-center min-h-[50vh] p-8">
      <div className="w-full max-w-md">
        <ErrorState
          title="Chat area error"
          description="The chat area encountered a problem. Try again to restore it."
          action={{ label: "Retry", onClick: reset }}
        />
      </div>
    </div>
  );

  const sourcesFallback = (reset: () => void) => (
    <div className="flex flex-col items-center justify-center min-h-[50vh] p-8">
      <div className="w-full max-w-md">
        <ErrorState
          title="Sources error"
          description="The sources panel encountered a problem. Try again to restore it."
          action={{ label: "Retry", onClick: reset }}
        />
      </div>
    </div>
  );

  return (
    <div className="flex h-full w-full overflow-hidden">
      {/* DESKTOP: Session Rail (persistent sidebar) */}
      <aside
        className={cn(
          "relative hidden md:flex md:flex-col md:shrink-0 md:border-r md:border-border md:bg-background md:transition-all md:duration-300 md:ease-in-out",
          sessionRailOpen ? "md:translate-x-0 md:opacity-100" : "md:w-0 md:opacity-0 md:overflow-hidden"
        )}
        style={{ width: sessionRailOpen ? `${sessionRailWidth}px` : "0px" }}
        aria-label="Chat sessions"
      >
        <ErrorBoundary fallback={sessionsFallback}>
          <SessionRail />
        </ErrorBoundary>
        {/* eslint-disable-next-line jsx-a11y-x/no-noninteractive-element-interactions -- role="separator" with resize handlers is the APG window-splitter pattern (keyboard + touch parity provided). */}
        <div
          className="absolute right-0 top-0 bottom-0 w-1 cursor-col-resize hover:bg-primary/20 active:bg-primary/40 transition-colors touch-none"
          onMouseDown={handleSessionRailResizeStart}
          onTouchStart={handleSessionRailTouchStart}
          onKeyDown={handleSessionRailKeyDown}
          role="separator"
          aria-label="Resize session panel"
          aria-orientation="vertical"
          aria-valuemin={240}
          aria-valuemax={400}
          aria-valuenow={sessionRailWidth}
          tabIndex={sessionRailOpen ? 0 : -1}
        />
      </aside>

      {/* MOBILE: Session Rail Sheet (slides from left). The Sheet ROOT stays
          mounted on every viewport (PRR-009): unmounting it on the breakpoint
          flip used to bypass Radix's close lifecycle, so focus was never
          restored to the trigger. Driving `open` with mobileSheetOpen &&
          isMobile keeps the desktop layout clean (UI-037 — closed Radix
          renders no portal/overlay) while letting the breakpoint flip run
          Radix's real close path and restore focus. */}
      <Sheet
        open={mobileSheetOpen && isMobile}
        onOpenChange={(open) => !open && setMobileSheetOpen(false)}
      >
        <SheetContent
          side="left"
          className="w-[280px] p-0 md:hidden"
          aria-labelledby="chat-sessions-title"
          aria-describedby="chat-sessions-desc"
        >
          <SheetHeader className="sr-only">
            <SheetTitle id="chat-sessions-title">Chat Sessions</SheetTitle>
            <SheetDescription id="chat-sessions-desc">Navigate between chat sessions</SheetDescription>
          </SheetHeader>
          <div className="flex h-full flex-col">
            <ErrorBoundary fallback={sessionsFallback}>
              <SessionRail />
            </ErrorBoundary>
          </div>
        </SheetContent>
      </Sheet>

      {/* MAIN TRANSCRIPT AREA */}
      <main
        className="flex flex-1 flex-col min-w-0 bg-background transition-[padding-bottom] duration-200 ease-in-out"
        /* Issue #689 (UI-R4-14): while the bottom evidence sheet is open on
           below-lg viewports, pad the chat column by the sheet height so the
           bottom-docked composer rides ABOVE the non-modal sheet instead of
           underneath it. Keep the 45vh literals in sync with the SheetContent
           height class below and with ActivityTray's behind-sheet list cap
           (ActivityTray.mobileDefault.test.tsx fails when they differ). The padding transition (review PRR-014) tracks
           the sheet's animated height instead of jumping ahead of it. */
        style={{ paddingBottom: isBelowLg && rightPaneOpen ? (sheetExpanded ? "85vh" : "45vh") : undefined }}
      >
        <header className="flex h-14 items-center gap-2 border-b border-border px-4">
          {/* Page-level heading landmark (sr-only) so screen-reader heading
              navigation has an h1 on this route (UI-HIER-1, #291). Rendered
              via the shared PageTitleHeader srOnly mode. */}
          <PageTitleHeader title="Chat" srOnly />
          {/* Session rail toggle — visible on all screen sizes */}
          <Button variant="ghost" size="icon" onClick={handleToggleSessionRail}
            aria-label={isMobile ? (mobileSheetOpen ? "Hide sessions" : "Show sessions") : (sessionRailOpen ? "Hide sessions" : "Show sessions")}
            aria-pressed={isMobile ? mobileSheetOpen : sessionRailOpen}>
            <PanelLeft className="h-5 w-5" aria-hidden="true" />
          </Button>
          {/* Active session title */}
          {activeSessionTitle && (
            <span className="flex-1 truncate text-sm font-medium text-foreground/80" title={activeSessionTitle}>
              {activeSessionTitle}
            </span>
          )}
          {!activeSessionTitle && <div className="flex-1" />}
          <GeneralChatLaunch />
          <VaultSelector />
          <ShareAction sessionId={activeSessionId ?? ""} />
          <Button variant="ghost" size="icon" onClick={handleExportChat}
            disabled={messages.length === 0}
            aria-label="Export chat">
            <Download className="h-5 w-5" aria-hidden="true" />
          </Button>
          <Button ref={rightPaneToggleRef} variant="ghost" size="icon" onClick={toggleRightPane}
            aria-label={rightPaneOpen ? "Hide details panel" : "Show details panel"}
            aria-pressed={rightPaneOpen}>
            <PanelRight className="h-5 w-5" aria-hidden="true" />
          </Button>
        </header>
        {/* Issue #685 (T1-13-S-03): a failed session load is visible and
            retryable. Kept outside <header> (its element order is
            source-inspected) and above the transcript so the composer stays
            mounted and usable. Exactly one Retry control on the page. */}
        {sessionLoadError && (
          <div
            role="alert"
            className="flex items-start gap-2 border-b border-destructive/40 bg-destructive/10 px-4 py-2"
            data-session-load-error
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-destructive" aria-hidden />
            <div className="min-w-0 flex-1">
              <p className="text-xs font-medium text-destructive">{sessionLoadError}</p>
              <Button
                variant="link"
                size="sm"
                className="h-auto p-0 text-destructive text-xs underline"
                onClick={() => setLoadAttempt((attempt) => attempt + 1)}
              >
                Retry
              </Button>
            </div>
          </div>
        )}
        <div className="flex-1 overflow-hidden">
          <ErrorBoundary fallback={transcriptFallback}>
            <TranscriptPane onSessionCreated={handleSessionCreated} />
          </ErrorBoundary>
        </div>
        {/* MOBILE: Safe area padding for iOS */}
        <div className="md:hidden" style={{ paddingBottom: 'env(safe-area-inset-bottom, 0px)' }} aria-hidden="true" />
      </main>

      {/* DESKTOP: Right Pane (persistent resizable sidebar) */}
      <aside
        className={cn(
          "relative hidden lg:flex lg:flex-col lg:shrink-0 lg:border-l lg:border-border lg:bg-background lg:transition-all lg:duration-300 lg:ease-in-out",
          rightPaneOpen ? "lg:translate-x-0 lg:opacity-100 blur-none" : "lg:w-0 lg:opacity-0 lg:overflow-hidden blur-xs"
        )}
        style={{ width: rightPaneOpen ? `${rightPaneWidth}px` : undefined }}
        aria-label="Details panel"
      >
        {rightPaneOpen && (
          // eslint-disable-next-line jsx-a11y-x/no-noninteractive-element-interactions -- APG window-splitter pattern (keyboard + touch parity provided; rendered only when rightPaneOpen is true so never a focusable-invisible tab stop).
          <div
            className="absolute left-0 top-0 bottom-0 w-1 cursor-col-resize hover:bg-primary/20 active:bg-primary/40 transition-colors hidden lg:block touch-none"
            onMouseDown={handleResizeStart}
            onTouchStart={handleResizeTouchStart}
            onKeyDown={handleResizeKeyDown}
            role="separator"
            aria-label="Resize details panel"
            aria-orientation="vertical"
            aria-valuemin={320}
            aria-valuemax={maxRightPaneWidth}
            aria-valuenow={rightPaneWidth}
            tabIndex={0}
          />
        )}
        <div className="flex h-full flex-col p-4 bg-card/80 shrink-0 w-full">
          <ErrorBoundary fallback={sourcesFallback}>
            <RightPane />
          </ErrorBoundary>
        </div>
      </aside>

      {/* MOBILE: Right Pane Sheet (slides from bottom, 45vh). Non-modal
          (PRODUCT-ENH-10): no overlay, no focus trap — composer and transcript
          stay interactive while the evidence drawer is open. */}
      {isBelowLg && (
        <Sheet
          modal={false}
          open={rightPaneOpen}
          onOpenChange={(open) => {
            if (!open) {
              if (setRightPaneOpenByUser) setRightPaneOpenByUser(false);
              else closeRightPane();
            }
          }}
        >
          {/* Review PRR-002: scroll lives on the inner region so SheetContent's
              built-in close stays pinned; the duplicated custom close was
              removed (the built-in control remains the single close). */}
          <SheetContent
            side="bottom"
            overlay={false}
            /* Issue #771 (UI-ENH-05): collapsed keeps the #689 45vh peek
               (ChatShell.test.tsx pins that class in the collapsed default);
               expanded snaps to 85vh. ActivityTray caps its list under the
               same 45vh peek (ActivityTray.mobileDefault.test.tsx ties them). */
            className={`flex ${sheetExpanded ? "h-[85vh]" : "h-[45vh]"} flex-col rounded-t-xl p-0 lg:hidden transition-[height] duration-200`}
            /* Review PRR-016: the sheet's data-state duration variants
               (500ms open / 300ms closed) out-specify the duration-200
               utility, so the height snap never ran at its declared speed.
               An inline transition-duration wins the cascade; the EXIT
               animation duration (animation-duration, also variant-set) is
               untouched. */
            style={{ transitionDuration: "200ms" }}
            /* The SheetTitle below overrides its id, so Radix's own
               aria-labelledby (which targets its generated titleId) dangles;
               point it at the real id. */
            aria-labelledby="evidence-sources-title"
            aria-describedby="evidence-sources-desc"
            onEscapeKeyDown={(event) => {
              // PRODUCT-ENH-10 via the Radix close path: DismissableLayer
              // swallows Escape at document-capture with preventDefault()
              // BEFORE the window-level handler above runs, so the mobile
              // sheet closes and restores focus itself. Consuming the
              // event here also stands Radix's own dismiss down — the
              // controlled `open` prop follows closeRightPane().
              event.preventDefault();
              closePaneAndRestoreFocus();
            }}
          >
            {/* Snap-point handle (issue #771 AC8): touch-action none keeps the
                browser from converting a handle drag into a native pan; the
                button is both the accessible toggle (click) and the drag
                handle (pointer events). */}
            <div className="flex shrink-0 items-center justify-center border-b border-border py-1">
              <button
                type="button"
                className="flex h-7 w-16 cursor-grab touch-none items-center justify-center rounded-full bg-muted focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 active:cursor-grabbing"
                aria-label={sheetExpanded ? "Collapse evidence sheet" : "Expand evidence sheet"}
                aria-expanded={sheetExpanded}
                onClick={() => {
                  if (sheetSuppressClickRef.current) {
                    sheetSuppressClickRef.current = false;
                    return;
                  }
                  setSheetExpanded((value) => !value);
                }}
                onPointerDown={handleSheetHandlePointerDown}
                onPointerUp={handleSheetHandlePointerUp}
                onPointerCancel={abortSheetGesture}
                onLostPointerCapture={abortSheetGesture}
              >
                <span className="h-1.5 w-10 rounded-full bg-muted-foreground/60" aria-hidden="true" />
              </button>
            </div>
            <SheetHeader className="shrink-0 px-4 pt-2 pb-2 border-b border-border">
              <SheetTitle id="evidence-sources-title" className="text-base text-left">Evidence</SheetTitle>
              <SheetDescription id="evidence-sources-desc" className="sr-only">
                View retrieved evidence and source documents
              </SheetDescription>
            </SheetHeader>
            <div className="flex flex-1 flex-col overflow-y-auto p-4 pt-2">
              <ErrorBoundary fallback={sourcesFallback}>
                <RightPane />
              </ErrorBoundary>
            </div>
          </SheetContent>
        </Sheet>
      )}
      {/* Keyboard Shortcuts Dialog - mounted app-wide in App.tsx (issue #775). */}
    </div>
  );
}
