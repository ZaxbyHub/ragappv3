import { create } from "zustand";
import { getMaxRightPaneWidth, isWideEvidenceViewport } from "./evidenceViewport";
import type { Source } from "@/lib/api";

const PINNED_SESSIONS_KEY = "ragapp_pinned_sessions";

export type RightPaneTab = "evidence" | "preview" | "wiki";

interface ChatShellState {
  sessionRailOpen: boolean;
  /** True only while the rail is closed because openRightPane() collapsed it
   *  (issue #1256 U-05); closeRightPane() restores the rail only then. */
  sessionRailAutoCollapsed: boolean;
  rightPaneOpen: boolean;
  rightPaneWidth: number;
  rightPaneUserPreference: boolean | null;
  sessionRailWidth: number;
  activeSessionId: string | null;
  activeSessionTitle: string | null;
  sessionListRefreshToken: number;
  sessionSearchQuery: string;
  pinnedSessionIds: number[];
  // Evidence pane state
  selectedEvidenceSource: Source | null;
  /** Message the current evidence selection originated from (jump anchor). */
  selectedEvidenceMessageId: string | null;
  /** Message whose citation chip should regain focus when the pane closes. */
  evidenceReturnFocusId: string | null;
  activeRightTab: RightPaneTab;
  /** True while the below-lg evidence sheet is open, at either snap (issue
   *  #1256); ChatShell owns it and clears it on close, at lg, and on
   *  unmount. While it is set ActivityTray drops the composer clearance and
   *  stays at its floor anchor, behind the sheet. */
  evidenceSheetOpen: boolean;
  setEvidenceSheetOpen: (open: boolean) => void;
  toggleSessionRail: () => void;
  toggleRightPane: () => void;
  /** Apply an intentional user choice and persist it across viewports. */
  setRightPaneOpenByUser: (open: boolean) => void;
  setRightPaneWidth: (width: number) => void;
  setSessionRailWidth: (width: number) => void;
  setActiveSessionId: (id: string | null) => void;
  setActiveSessionTitle: (title: string | null) => void;
  requestSessionListRefresh: () => void;
  openSessionRail: () => void;
  closeSessionRail: () => void;
  openRightPane: () => void;
  closeRightPane: () => void;
  setSessionSearchQuery: (query: string) => void;
  togglePinSession: (sessionId: number) => void;
  isSessionPinned: (sessionId: number) => boolean;
  /**
   * Identity-boundary reset (issue #823): the rail's search query is
   * user-typed text and the pin list is user-scoped metadata persisted to
   * localStorage — neither may survive a logout / different-principal login.
   */
  clearIdentityScopedState: () => void;
  // Evidence pane actions
  setSelectedEvidenceSource: (source: Source | null) => void;
  setSelectedEvidenceMessageId: (id: string | null) => void;
  setEvidenceReturnFocusId: (id: string | null) => void;
  /** Clear the whole evidence selection (source, jump anchor, focus target). */
  resetEvidenceSelection: () => void;
  setActiveRightTab: (tab: RightPaneTab) => void;
}

const DEFAULT_RIGHT_PANE_WIDTH = 400;
const MIN_RIGHT_PANE_WIDTH = 320;
const MAX_WIDE_RIGHT_PANE_WIDTH = 1200;
const RIGHT_PANE_PREFERENCE_KEY = "ragapp_right_pane_open";
const loadRightPanePreference = (): boolean | null => {
  if (typeof window === "undefined") return null;
  try {
    const stored = window.localStorage.getItem(RIGHT_PANE_PREFERENCE_KEY);
    if (stored === "true") return true;
    if (stored === "false") return false;
  } catch {
    // Storage may be unavailable; use the responsive default.
  }
  return null;
};

const persistRightPanePreference = (open: boolean): void => {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(RIGHT_PANE_PREFERENCE_KEY, String(open));
  } catch {
    // Keep the in-memory choice even when browser storage is unavailable.
  }
};

const getDefaultRightPaneWidth = (): number => {
  if (typeof window === "undefined" || !isWideEvidenceViewport()) {
    return DEFAULT_RIGHT_PANE_WIDTH;
  }
  return Math.min(MAX_WIDE_RIGHT_PANE_WIDTH, Math.round(window.innerWidth * 0.3));
};

const MIN_SESSION_RAIL_WIDTH = 240;
const MAX_SESSION_RAIL_WIDTH = 400;
const DEFAULT_SESSION_RAIL_WIDTH = 320;

// Issue #1256 (U-05): at 1024-1599px the nav rail (240) + session rail (320)
// + evidence pane (400) leave the transcript under ~500px, so opening the
// pane auto-collapses the session rail there and closing it restores the rail
// unless the user changed the rail meanwhile. Below lg the rail is not a
// desktop column and at >=1600px there is room for all three: untouched.
const RAIL_AUTO_COLLAPSE_BELOW = 1600;
const shouldAutoCollapseRail = () => {
  if (typeof window === "undefined") return false;
  return window.innerWidth >= 1024 && window.innerWidth < RAIL_AUTO_COLLAPSE_BELOW;
};

// Load pinned sessions from localStorage
const loadPinnedSessions = (): number[] => {
  if (typeof window === "undefined") return [];
  try {
    const stored = localStorage.getItem(PINNED_SESSIONS_KEY);
    if (stored) {
      const parsed = JSON.parse(stored);
      if (Array.isArray(parsed)) {
        return parsed.filter((id): id is number => typeof id === "number");
      }
    }
  } catch {
    // Fallback to empty array on parse error
  }
  return [];
};

// Persist pinned sessions to localStorage. Returns whether the write landed —
// callers keep the in-memory list coherent with storage on failure (F-005).
const persistPinnedSessions = (ids: number[]): boolean => {
  if (typeof window === "undefined") return false;
  try {
    localStorage.setItem(PINNED_SESSIONS_KEY, JSON.stringify(ids));
    return true;
  } catch {
    // Quota/security failure: report so state can revert to storage truth.
    return false;
  }
};

// The session rail defaults open only at >=lg (1024px) — the same breakpoint
// ChatShell's useIsMobile(1024) uses for the below-lg evidence sheet. Between
// md and lg the expanded nav rail (240px) plus a 320px session rail leaves
// the chat column ~208px (issue #689 / UI-R1-03), so below lg the rail
// starts CLOSED by default; the user can still open it from its toggle at
// any width (reopening it at 768px narrows the column again — user choice).
// SSR/jsdom (innerWidth 1024) sees the same open default as before.
const isDesktopViewport = () => {
  if (typeof window === "undefined") return true;
  return window.innerWidth >= 1024;
};

export const useChatShellStore = create<ChatShellState>((set, get) => ({
  sessionRailOpen: isDesktopViewport(),
  sessionRailAutoCollapsed: false,
  rightPaneOpen: loadRightPanePreference() ?? isWideEvidenceViewport(),
  rightPaneUserPreference: loadRightPanePreference(),
  rightPaneWidth: getDefaultRightPaneWidth(),
  sessionRailWidth: DEFAULT_SESSION_RAIL_WIDTH,
  activeSessionId: null,
  activeSessionTitle: null,
  sessionListRefreshToken: 0,
  sessionSearchQuery: "",
  pinnedSessionIds: loadPinnedSessions(),
  // Evidence pane state
  selectedEvidenceSource: null,
  selectedEvidenceMessageId: null,
  evidenceReturnFocusId: null,
  activeRightTab: "evidence",
  evidenceSheetOpen: false,
  setEvidenceSheetOpen: (open) => set({ evidenceSheetOpen: open }),
  toggleSessionRail: () =>
    set((state) => ({ sessionRailOpen: !state.sessionRailOpen, sessionRailAutoCollapsed: false })),
  toggleRightPane: () => {
    get().setRightPaneOpenByUser(!get().rightPaneOpen);
  },
  setRightPaneOpenByUser: (open) => {
    if (open) get().openRightPane();
    else get().closeRightPane();
    persistRightPanePreference(open);
    set({ rightPaneUserPreference: open });
  },
  setRightPaneWidth: (width) =>
    set({ rightPaneWidth: Math.max(MIN_RIGHT_PANE_WIDTH, Math.min(getMaxRightPaneWidth(), width)) }),
  setSessionRailWidth: (width) => set({ sessionRailWidth: Math.max(MIN_SESSION_RAIL_WIDTH, Math.min(MAX_SESSION_RAIL_WIDTH, width)) }),
  setActiveSessionId: (id) => set({ activeSessionId: id }),
  setActiveSessionTitle: (title) => set({ activeSessionTitle: title }),
  requestSessionListRefresh: () =>
    set((state) => ({ sessionListRefreshToken: state.sessionListRefreshToken + 1 })),
  // A manual rail choice clears the auto-collapse marker, so closing the
  // pane never overrides it (issue #1256 Design 4).
  openSessionRail: () => set({ sessionRailOpen: true, sessionRailAutoCollapsed: false }),
  closeSessionRail: () => set({ sessionRailOpen: false, sessionRailAutoCollapsed: false }),
  openRightPane: () =>
    set((state) =>
      // Only the closed -> open transition collapses the rail: re-opening an
      // already-open pane (another citation click) must not re-collapse a
      // rail the user reopened while the pane was showing.
      !state.rightPaneOpen && state.sessionRailOpen && shouldAutoCollapseRail()
        ? { rightPaneOpen: true, sessionRailOpen: false, sessionRailAutoCollapsed: true }
        : { rightPaneOpen: true }
    ),
  closeRightPane: () =>
    set((state) =>
      state.sessionRailAutoCollapsed
        ? { rightPaneOpen: false, sessionRailOpen: true, sessionRailAutoCollapsed: false }
        : { rightPaneOpen: false }
    ),
  setSessionSearchQuery: (query) => set({ sessionSearchQuery: query }),
  togglePinSession: (sessionId) => {
    // Issue #685 (T1-13-S2-11): re-read storage instead of trusting the
    // in-memory list — another tab may have pinned/unpinned sessions since
    // this tab loaded, and rewriting from memory would silently drop them.
    const current = loadPinnedSessions();
    const isPinned = current.includes(sessionId);
    const newIds = isPinned
      ? current.filter((id) => id !== sessionId)
      : [...current, sessionId];
    // F-005: if the write fails (quota exhausted), keep memory equal to
    // storage — a phantom in-memory pin could otherwise never be unpinned,
    // because the next toggle would re-read storage and compute "pin" again.
    if (persistPinnedSessions(newIds)) {
      set({ pinnedSessionIds: newIds });
    } else {
      set({ pinnedSessionIds: current });
    }
  },
  isSessionPinned: (sessionId) => {
    return get().pinnedSessionIds.includes(sessionId);
  },
  clearIdentityScopedState: () => {
    // Keep the memory==storage invariant from F-005: clear through the
    // same persistence helper togglePinSession uses.
    persistPinnedSessions([]);
    set({ pinnedSessionIds: [], sessionSearchQuery: "" });
  },
  // Evidence pane actions
  setSelectedEvidenceSource: (source) => set({ selectedEvidenceSource: source }),
  setSelectedEvidenceMessageId: (id) => set({ selectedEvidenceMessageId: id }),
  setEvidenceReturnFocusId: (id) => set({ evidenceReturnFocusId: id }),
  resetEvidenceSelection: () =>
    set({
      selectedEvidenceSource: null,
      selectedEvidenceMessageId: null,
      evidenceReturnFocusId: null,
    }),
  setActiveRightTab: (tab) => set({ activeRightTab: tab }),
}));

// Issue #685 (external review F-007 / review PRR-007): keep this tab's pinned
// list coherent with edits from other tabs. The storage event fires only for
// cross-document changes, and the persisted value is authoritative — REPLACE
// from it (a union would resurrect pins another tab just removed). A removal
// or clear of the key (newValue === null, or a cross-tab clear() surfacing as
// key === null) means the pins are gone: mirror that instead of leaving stale
// in-memory pins that a later toggle would resurrect.
if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    if (event.key !== null && event.key !== PINNED_SESSIONS_KEY) return;
    if (event.newValue === null) {
      useChatShellStore.setState({ pinnedSessionIds: [] });
      return;
    }
    let next: number[] = [];
    try {
      const parsed = JSON.parse(event.newValue);
      if (Array.isArray(parsed)) {
        next = parsed.filter((id): id is number => typeof id === "number");
      }
    } catch {
      // Unparseable external write: fall back to empty rather than keeping a
      // list that no longer matches storage.
    }
    useChatShellStore.setState({ pinnedSessionIds: next });
  });
}
