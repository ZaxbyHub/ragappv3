import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { BrowserRouter, Routes, Route } from "react-router-dom";
import ChatShell from "./ChatShell";

// Mock matchMedia for useIsMobile hook. Tests can flip `matchMediaMatches` to
// simulate viewports below a given breakpoint (mobile/tablet). Default is
// desktop (no media query matches).
let matchMediaMatches = false;
Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: vi.fn().mockImplementation((query: string) => ({
    get matches() {
      return matchMediaMatches;
    },
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })),
});

// Create a mutable mock store state
let mockStoreState = {
  sessionRailOpen: true,
  rightPaneOpen: false,
  rightPaneWidth: 320,
  sessionRailWidth: 280,
  activeSessionId: null as string | null,
  activeSessionTitle: null as string | null,
  sessionListRefreshToken: 0,
  activeRightTab: "evidence" as "evidence" | "preview",
  sessionSearchQuery: "",
  pinnedSessionIds: [] as number[],
  selectedEvidenceSource: null,
  selectedEvidenceMessageId: null as string | null,
  evidenceReturnFocusId: null as string | null,
  mobileSheetOpen: false,
  setMobileSheetOpen: vi.fn(),
  toggleSessionRail: vi.fn(),
  toggleRightPane: vi.fn(),
  setRightPaneWidth: vi.fn(),
  setSessionRailWidth: vi.fn(),
  setActiveSessionId: vi.fn(),
  setActiveSessionTitle: vi.fn(),
  requestSessionListRefresh: vi.fn(),
  openSessionRail: vi.fn(),
  closeSessionRail: vi.fn(),
  openRightPane: vi.fn(),
  closeRightPane: vi.fn(),
  setActiveRightTab: vi.fn(),
  setSessionSearchQuery: vi.fn(),
  togglePinSession: vi.fn(),
  isSessionPinned: vi.fn(),
  setSelectedEvidenceSource: vi.fn(),
  resetEvidenceSelection: vi.fn(),
  getState: () => mockStoreState,
};

// Mock the Sheet component from @/components/ui/sheet
// Faithful to Radix: the root is ALWAYS mounted, but children (portal/overlay/
// content) only exist while `open` is truthy — a closed Sheet renders no
// content (UI-037) yet keeps its root in the DOM so Radix can run the real
// close lifecycle and restore focus on breakpoint flips (PRR-009).
vi.mock("@/components/ui/sheet", () => ({
  Sheet: ({ children, open, modal }: { children: React.ReactNode; open?: boolean; modal?: boolean; onOpenChange?: (open: boolean) => void }) => {
    return <div data-testid="sheet-mock" data-open={open ? "true" : "false"} data-modal={modal === false ? "false" : "true"}>{open ? children : null}</div>;
  },
  SheetContent: ({
    children,
    className,
    side,
    overlay,
    onEscapeKeyDown,
  }: {
    children: React.ReactNode;
    className?: string;
    side?: string;
    overlay?: boolean;
    // Faithful to Radix DialogContent: DismissableLayer invokes this on
    // Escape at document-capture (before window-level listeners), so the
    // #1060 regression test drives it through the DOM-node property below.
    onEscapeKeyDown?: (event: { preventDefault: () => void }) => void;
  }) => (
    <div
      data-testid="sheet-content"
      data-side={side}
      data-overlay={overlay === false ? "false" : "true"}
      className={className}
      ref={(el) => {
        if (el) {
          (el as HTMLElement & { onEscapeKeyDown?: (event: { preventDefault: () => void }) => void }).onEscapeKeyDown = onEscapeKeyDown;
        }
      }}
    >
      {children}
    </div>
  ),
  SheetHeader: ({ children, className }: { children: React.ReactNode; className?: string }) => (
    <div data-testid="sheet-header" className={className}>
      {children}
    </div>
  ),
  SheetTitle: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="sheet-title">{children}</div>
  ),
  SheetDescription: ({ children }: { children: React.ReactNode }) => (
    <p data-testid="sheet-description">{children}</p>
  ),
  SheetClose: ({ children, onClick }: { children?: React.ReactNode; onClick?: () => void }) => (
    <button data-testid="sheet-close" onClick={onClick}>{children}</button>
  ),
}));

// Mock the store — getState is attached to the hook itself (zustand shape) so
// ChatShell's useChatShellStore.getState().resetEvidenceSelection() works.
vi.mock("@/stores/useChatShellStore", () => {
  const makeHook = () => {
    const hook = vi.fn(() => mockStoreState);
    (hook as unknown as { getState: () => typeof mockStoreState }).getState = () => mockStoreState;
    return hook;
  };
  const hook = makeHook();
  return { __esModule: true, default: hook, useChatShellStore: hook };
});

// Issue #507 (UI-001): keep transcript responses controllable. The layout
// tests do not need a live session list request at mount.
const chatShellGetChatSession = vi.hoisted(() =>
  vi.fn(async () => ({ messages: [] }))
);
vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    getSettings: async () => ({ chat_message_max_chars: 20000 }),
    getChatSession: chatShellGetChatSession,
    listChatSessions: async () => ({ sessions: [] }),
  };
});

afterEach(async () => {
  // Let the already-resolved API fixtures finish their React updates.
  await act(async () => {});
});

describe("ChatShell Mobile Layout", () => {
  beforeEach(() => {
    // Reset mock store state before each test
    mockStoreState = {
      sessionRailOpen: false,
      rightPaneOpen: false,
      rightPaneWidth: 320,
      sessionRailWidth: 280,
      activeSessionId: null,
      activeSessionTitle: null,
      sessionListRefreshToken: 0,
      activeRightTab: "evidence",
      sessionSearchQuery: "",
      pinnedSessionIds: [],
      selectedEvidenceSource: null,
      selectedEvidenceMessageId: null,
      evidenceReturnFocusId: null,
      mobileSheetOpen: false,
      setMobileSheetOpen: vi.fn(),
      toggleSessionRail: vi.fn(),
      toggleRightPane: vi.fn(),
      setRightPaneWidth: vi.fn(),
      setSessionRailWidth: vi.fn(),
      setActiveSessionId: vi.fn(),
      setActiveSessionTitle: vi.fn(),
      requestSessionListRefresh: vi.fn(),
      openSessionRail: vi.fn(),
      closeSessionRail: vi.fn(),
      openRightPane: vi.fn(),
      closeRightPane: vi.fn(),
      setActiveRightTab: vi.fn(),
      setSessionSearchQuery: vi.fn(),
      togglePinSession: vi.fn(),
      isSessionPinned: vi.fn(),
      setSelectedEvidenceSource: vi.fn(),
      resetEvidenceSelection: vi.fn(),
      getState: () => mockStoreState,
    };
    // Default: desktop viewport (no media queries match => isMobile/isBelowLg=false)
    matchMediaMatches = false;
    vi.clearAllMocks();
  });

  describe("test_session_rail_desktop_aside_hidden_on_mobile", () => {
    it("session rail desktop aside has hidden class and md:flex classes", () => {
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      const sessionRail = document.querySelector('aside[aria-label="Chat sessions"]');
      expect(sessionRail).toBeDefined();
      expect(sessionRail?.className).toContain("hidden");
      expect(sessionRail?.className).toContain("md:flex");
    });
  });

  describe("test_session_rail_sheet_renders_when_open", () => {
    it("session rail Sheet renders its left content on mobile when open (UI-037)", () => {
      // The Sheet root is always mounted; open = mobileSheetOpen && isMobile.
      // mobileSheetOpen is component-local state, so open it through the real
      // toggle (on mobile the PanelLeft button drives setMobileSheetOpen).
      matchMediaMatches = true;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      fireEvent.click(screen.getByLabelText("Show sessions"));

      const leftContent = document.querySelector(
        '[data-testid="sheet-content"][data-side="left"]'
      );
      // On mobile with the sheet open, the left SheetContent IS rendered.
      expect(leftContent).not.toBeNull();
      expect(
        leftContent?.closest('[data-testid="sheet-mock"]')?.getAttribute("data-open")
      ).toBe("true");
    });

    it("session rail Sheet stays mounted but renders NO left content on desktop (PRR-009 + UI-037)", () => {
      // Desktop (no media query matches) => isMobile false => open =
      // mobileSheetOpen && isMobile is false even when the open flag is set,
      // so a closed Radix Sheet renders no portal/overlay content. The ROOT
      // must stay in the DOM so Radix can run its real close (focus restore)
      // when the breakpoint flips (PRR-009).
      matchMediaMatches = false;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      const leftSheets = document.querySelectorAll(
        '[data-testid="sheet-content"][data-side="left"]'
      );
      expect(leftSheets.length).toBe(0);

      const roots = document.querySelectorAll('[data-testid="sheet-mock"]');
      // On desktop only the sessions Sheet root is mounted (the right-pane
      // Sheet is gated on isBelowLg) and it is present-but-closed.
      expect(roots).toHaveLength(1);
      expect(roots[0].getAttribute("data-open")).toBe("false");
    });
  });

  describe("test_right_pane_desktop_aside_hidden_on_mobile", () => {
    it("right pane desktop aside has hidden class and lg:flex classes", () => {
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      const rightPane = document.querySelector('aside[aria-label="Details panel"]');
      expect(rightPane).toBeDefined();
      expect(rightPane?.className).toContain("hidden");
      expect(rightPane?.className).toContain("lg:flex");
    });
  });

  describe("test_right_pane_sheet_renders_45vh", () => {
    it("right pane Sheet renders at 45vh on below-lg viewports when rightPaneOpen and activeRightTab !== workspace", () => {
      mockStoreState.rightPaneOpen = true;
      mockStoreState.activeRightTab = "evidence";
      // Simulate below-lg viewport (tablet/mobile)
      matchMediaMatches = true;

      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      // Find the Sheet content with side="bottom" and 45vh height (issue #689
      // / UI-R4-14: 75vh covered the composer; the chat column is padded by
      // the same height while the sheet is open so the composer stays above
      // the non-modal sheet).
      const sheetContents = document.querySelectorAll('[data-testid="sheet-content"]');
      const bottomSheets = Array.from(sheetContents).filter((el) => el.getAttribute("data-side") === "bottom");
      const has45vh = bottomSheets.some((el) => el.className.includes("h-[45vh]"));
      expect(has45vh).toBe(true);
    });
  });

  describe("test_chat_column_padded_while_sheet_open", () => {
    it("chat <main> carries paddingBottom 45vh while the sheet is open below-lg, and none when closed (fb F-4)", () => {
      // The composer stays above the non-modal sheet only while <main>'s
      // padding matches the sheet height; pin both states so the two 45vh
      // literals cannot drift apart silently.
      mockStoreState.rightPaneOpen = true;
      mockStoreState.activeRightTab = "evidence";
      matchMediaMatches = true; // below-lg

      const { unmount } = render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      const chatMain = document.querySelector("main.bg-background");
      expect(chatMain).not.toBeNull();
      expect((chatMain as HTMLElement).style.paddingBottom).toBe("45vh");
      unmount();

      mockStoreState.rightPaneOpen = false;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const closedMain = document.querySelector("main.bg-background");
      expect(closedMain).not.toBeNull();
      const pad = (closedMain as HTMLElement).style.paddingBottom;
      expect(pad === "" || pad === "0px").toBe(true);
    });
  });

  describe("test_evidence_sheet_open_flag (issue #1256)", () => {
    it("publishes evidenceSheetOpen while the below-lg sheet is open at either snap, and clears it on close and unmount", () => {
      const setEvidenceSheetOpen = vi.fn();
      (mockStoreState as unknown as Record<string, unknown>).setEvidenceSheetOpen = setEvidenceSheetOpen;
      mockStoreState.rightPaneOpen = true;
      mockStoreState.activeRightTab = "evidence";
      matchMediaMatches = true; // below-lg

      const view = render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      // Peek (45vh): published.
      expect(setEvidenceSheetOpen).toHaveBeenCalledTimes(1);
      expect(setEvidenceSheetOpen).toHaveBeenLastCalledWith(true);

      // Snapping between 45vh and 85vh keeps the flag set (no re-publish).
      fireEvent.click(screen.getByRole("button", { name: "Expand evidence sheet" }));
      fireEvent.click(screen.getByRole("button", { name: "Collapse evidence sheet" }));
      expect(setEvidenceSheetOpen).toHaveBeenCalledTimes(1);

      // Closing the pane clears it.
      mockStoreState.rightPaneOpen = false;
      view.rerender(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      expect(setEvidenceSheetOpen).toHaveBeenLastCalledWith(false);

      // Re-opening publishes again; unmount clears it.
      mockStoreState.rightPaneOpen = true;
      view.rerender(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      expect(setEvidenceSheetOpen).toHaveBeenLastCalledWith(true);
      view.unmount();
      expect(setEvidenceSheetOpen).toHaveBeenLastCalledWith(false);
    });

    it("does not publish evidenceSheetOpen at lg+ with the pane open", () => {
      const setEvidenceSheetOpen = vi.fn();
      (mockStoreState as unknown as Record<string, unknown>).setEvidenceSheetOpen = setEvidenceSheetOpen;
      mockStoreState.rightPaneOpen = true;
      mockStoreState.activeRightTab = "evidence";
      matchMediaMatches = false; // lg+

      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      expect(setEvidenceSheetOpen).not.toHaveBeenCalled();
    });
  });

  describe("test_right_pane_sheet_not_mounted_on_desktop", () => {
    it("right pane Sheet (side=bottom) is NOT mounted on desktop (lg+) so the Radix SheetPortal overlay does not dim the viewport", () => {
      mockStoreState.rightPaneOpen = true;
      mockStoreState.activeRightTab = "evidence";
      // Default matchMediaMatches=false simulates desktop (>= lg)

      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      // On desktop, the bottom-sheet right pane MUST NOT be rendered —
      // otherwise the portaled SheetOverlay would dim the entire page.
      const sheetContents = document.querySelectorAll('[data-testid="sheet-content"]');
      const bottomSheets = Array.from(sheetContents).filter((el) => el.getAttribute("data-side") === "bottom");
      expect(bottomSheets.length).toBe(0);
    });

  });

  describe("test_panel_left_toggle_visible_on_all_screens", () => {
    it("PanelLeft toggle button is visible on all screen sizes (no md:hidden)", () => {
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      // md:hidden was removed so the toggle is visible on desktop too
      const sessionToggle = screen.getByLabelText(/Show sessions|Hide sessions/);
      expect(sessionToggle).toBeDefined();
      expect(sessionToggle.className).not.toContain("md:hidden");
    });
  });

  describe("test_ios_safe_area_div_exists", () => {
    it("iOS safe area div exists with correct style", () => {
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      // Get the main element and check its children for safe area div
      const mainElement = document.querySelector('main');
      expect(mainElement).toBeDefined();
      
      // Find the safe area div as a direct child of main
      const children = mainElement?.querySelectorAll(':scope > div');
      const safeAreaDiv = Array.from(children || []).find(
        (div) => {
          const html = div.outerHTML;
          return html.includes('md:hidden') || div.getAttribute('aria-hidden') === 'true';
        }
      );
      
      expect(safeAreaDiv).toBeDefined();
    });
  });

  describe("test_resize_handle_hidden_on_mobile", () => {
    it("resize handle is not rendered when lg breakpoint is not active (hidden lg:block)", () => {
      mockStoreState.rightPaneOpen = true;

      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      // The resize handle should have hidden lg:block class
      const resizeHandle = document.querySelector('[role="separator"][aria-label="Resize details panel"]');
      expect(resizeHandle).toBeDefined();
      expect(resizeHandle?.className).toContain("hidden");
      expect(resizeHandle?.className).toContain("lg:block");
    });
  });

  describe("test_panel_right_toggle_visible_all_sizes", () => {
    it("PanelRight toggle button is visible on all sizes (no md:hidden)", () => {
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );

      const rightPaneToggle = screen.getByLabelText("Show details panel");
      expect(rightPaneToggle).toBeDefined();
      expect(rightPaneToggle.className).not.toContain("md:hidden");
    });
  });

  describe("resize handler rAF coalescing", () => {
    it("coalesces details panel mousemove width updates to one animation frame", () => {
      const rafCallbacks: FrameRequestCallback[] = [];
      const requestAnimationFrameSpy = vi
        .spyOn(window, "requestAnimationFrame")
        .mockImplementation((cb) => {
          rafCallbacks.push(cb);
          return rafCallbacks.length;
        });
      const cancelAnimationFrameSpy = vi
        .spyOn(window, "cancelAnimationFrame")
        .mockImplementation(() => undefined);

      mockStoreState.rightPaneOpen = true;

      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      requestAnimationFrameSpy.mockClear();
      rafCallbacks.length = 0;

      fireEvent.mouseDown(screen.getByRole("separator", { name: "Resize details panel" }), {
        clientX: 500,
      });
      fireEvent.mouseMove(document, { clientX: 480 });
      fireEvent.mouseMove(document, { clientX: 450 });

      expect(mockStoreState.setRightPaneWidth).not.toHaveBeenCalled();
      expect(requestAnimationFrameSpy).toHaveBeenCalled();

      act(() => {
        rafCallbacks.forEach((cb) => cb(0));
      });

      expect(mockStoreState.setRightPaneWidth).toHaveBeenCalledTimes(1);
      expect(mockStoreState.setRightPaneWidth).toHaveBeenCalledWith(370);

      requestAnimationFrameSpy.mockRestore();
      cancelAnimationFrameSpy.mockRestore();
    });

    it("coalesces session rail mousemove width updates to one animation frame", () => {
      const rafCallbacks: FrameRequestCallback[] = [];
      const requestAnimationFrameSpy = vi
        .spyOn(window, "requestAnimationFrame")
        .mockImplementation((cb) => {
          rafCallbacks.push(cb);
          return rafCallbacks.length;
        });
      const cancelAnimationFrameSpy = vi
        .spyOn(window, "cancelAnimationFrame")
        .mockImplementation(() => undefined);

      mockStoreState.sessionRailOpen = true;

      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      requestAnimationFrameSpy.mockClear();
      rafCallbacks.length = 0;

      fireEvent.mouseDown(screen.getByRole("separator", { name: "Resize session panel" }), {
        clientX: 200,
      });
      fireEvent.mouseMove(document, { clientX: 230 });
      fireEvent.mouseMove(document, { clientX: 260 });

      expect(mockStoreState.setSessionRailWidth).not.toHaveBeenCalled();
      expect(requestAnimationFrameSpy).toHaveBeenCalled();

      act(() => {
        rafCallbacks.forEach((cb) => cb(0));
      });

      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledTimes(1);
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledWith(340);

      requestAnimationFrameSpy.mockRestore();
      cancelAnimationFrameSpy.mockRestore();
    });
  });
});

// WCAG 2.1.1 (Keyboard) + 2.5.1 (Pointer Gestures) parity for the resize
// handles — see issue #394 LOW-1.
describe("ChatShell resize handle keyboard + touch parity", () => {
  beforeEach(() => {
    mockStoreState = {
      sessionRailOpen: true,
      rightPaneOpen: false,
      rightPaneWidth: 320,
      sessionRailWidth: 280,
      activeSessionId: null,
      activeSessionTitle: null,
      sessionListRefreshToken: 0,
      activeRightTab: "evidence",
      sessionSearchQuery: "",
      pinnedSessionIds: [],
      selectedEvidenceSource: null,
      selectedEvidenceMessageId: null,
      evidenceReturnFocusId: null,
      mobileSheetOpen: false,
      setMobileSheetOpen: vi.fn(),
      toggleSessionRail: vi.fn(),
      toggleRightPane: vi.fn(),
      setRightPaneWidth: vi.fn(),
      setSessionRailWidth: vi.fn(),
      setActiveSessionId: vi.fn(),
      setActiveSessionTitle: vi.fn(),
      requestSessionListRefresh: vi.fn(),
      openSessionRail: vi.fn(),
      closeSessionRail: vi.fn(),
      openRightPane: vi.fn(),
      closeRightPane: vi.fn(),
      setActiveRightTab: vi.fn(),
      setSessionSearchQuery: vi.fn(),
      togglePinSession: vi.fn(),
      isSessionPinned: vi.fn(),
      setSelectedEvidenceSource: vi.fn(),
      resetEvidenceSelection: vi.fn(),
      getState: () => mockStoreState,
    };
  });

  describe("session rail handle", () => {
    it("is focusable (tabIndex=0) when rail is open", () => {
      mockStoreState.sessionRailOpen = true;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      expect(handle.tabIndex).toBe(0);
    });

    it("is NOT focusable (tabIndex=-1) when rail is collapsed (WCAG 2.4.7)", () => {
      mockStoreState.sessionRailOpen = false;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      expect(handle.tabIndex).toBe(-1);
    });

    it("ArrowRight grows the rail by 16px (drag-consistent)", () => {
      mockStoreState.sessionRailOpen = true;
      mockStoreState.sessionRailWidth = 280;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      fireEvent.keyDown(handle, { key: "ArrowRight" });
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledTimes(1);
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledWith(280 + 16);
    });

    it("ArrowLeft shrinks the rail by 16px", () => {
      mockStoreState.sessionRailOpen = true;
      mockStoreState.sessionRailWidth = 280;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      fireEvent.keyDown(handle, { key: "ArrowLeft" });
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledWith(280 - 16);
    });

    it("ArrowUp/ArrowDown are ignored", () => {
      mockStoreState.sessionRailOpen = true;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      fireEvent.keyDown(handle, { key: "ArrowUp" });
      fireEvent.keyDown(handle, { key: "ArrowDown" });
      expect(mockStoreState.setSessionRailWidth).not.toHaveBeenCalled();
    });

    it("exposes aria-valuenow/min/max for the focusable separator widget", () => {
      mockStoreState.sessionRailOpen = true;
      mockStoreState.sessionRailWidth = 280;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      expect(handle.getAttribute("aria-valuenow")).toBe("280");
      expect(handle.getAttribute("aria-valuemin")).toBe("240");
      expect(handle.getAttribute("aria-valuemax")).toBe("400");
    });

    it("touch drag updates width via the store setter (rAF-coalesced)", () => {
      const rafCallbacks: FrameRequestCallback[] = [];
      const requestAnimationFrameSpy = vi
        .spyOn(window, "requestAnimationFrame")
        .mockImplementation((cb) => {
          rafCallbacks.push(cb);
          return rafCallbacks.length;
        });

      mockStoreState.sessionRailOpen = true;
      mockStoreState.sessionRailWidth = 280;

      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      requestAnimationFrameSpy.mockClear();
      rafCallbacks.length = 0;

      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      fireEvent.touchStart(handle, {
        touches: [{ clientX: 200 } as unknown as Touch],
      });
      fireEvent.touchMove(document, {
        touches: [{ clientX: 240 } as unknown as Touch],
      });

      expect(mockStoreState.setSessionRailWidth).not.toHaveBeenCalled();
      act(() => {
        rafCallbacks.forEach((cb) => cb(0));
      });
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledTimes(1);
      // startWidth (280) + delta (240-200=40) = 320
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledWith(320);

      requestAnimationFrameSpy.mockRestore();
    });
  });

  describe("right pane handle", () => {
    it("is positioned absolutely inside a relative aside so it has visible height (WCAG 2.4.7)", () => {
      // Regression guard for reviewer finding: handle was previously
      // position:relative with no height, making the new tabIndex={0}
      // create a focusable-invisible element. Now aside is relative and
      // handle is absolute (matches the session-rail pattern).
      mockStoreState.rightPaneOpen = true;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize details panel" });
      // The handle must be absolutely positioned so top:0/bottom:0 stretch it.
      expect(handle.className).toContain("absolute");
      expect(handle.className).not.toContain("relative");
      // The parent <aside> must be the positioned ancestor.
      const aside = handle.closest("aside");
      expect(aside?.className).toContain("relative");
    });

    it("ArrowLeft grows the pane by 16px (drag-consistent — opposite sign)", () => {
      mockStoreState.rightPaneOpen = true;
      mockStoreState.rightPaneWidth = 400;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize details panel" });
      fireEvent.keyDown(handle, { key: "ArrowLeft" });
      expect(mockStoreState.setRightPaneWidth).toHaveBeenCalledTimes(1);
      expect(mockStoreState.setRightPaneWidth).toHaveBeenCalledWith(400 + 16);
    });

    it("ArrowRight shrinks the pane by 16px", () => {
      mockStoreState.rightPaneOpen = true;
      mockStoreState.rightPaneWidth = 400;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize details panel" });
      fireEvent.keyDown(handle, { key: "ArrowRight" });
      expect(mockStoreState.setRightPaneWidth).toHaveBeenCalledWith(400 - 16);
    });

    it("exposes aria-valuenow/min/max for the focusable separator widget", () => {
      mockStoreState.rightPaneOpen = true;
      mockStoreState.rightPaneWidth = 400;
      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      const handle = screen.getByRole("separator", { name: "Resize details panel" });
      expect(handle.getAttribute("aria-valuenow")).toBe("400");
      expect(handle.getAttribute("aria-valuemin")).toBe("320");
      expect(handle.getAttribute("aria-valuemax")).toBe("600");
    });

    it("touch drag updates width via the store setter (rAF-coalesced, reversed sign)", () => {
      const rafCallbacks: FrameRequestCallback[] = [];
      const requestAnimationFrameSpy = vi
        .spyOn(window, "requestAnimationFrame")
        .mockImplementation((cb) => {
          rafCallbacks.push(cb);
          return rafCallbacks.length;
        });

      mockStoreState.rightPaneOpen = true;
      mockStoreState.rightPaneWidth = 400;

      render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
      requestAnimationFrameSpy.mockClear();
      rafCallbacks.length = 0;

      const handle = screen.getByRole("separator", { name: "Resize details panel" });
      // Drag LEFT (clientX decreases) = pane GROWS (delta = startX - clientX > 0)
      fireEvent.touchStart(handle, {
        touches: [{ clientX: 500 } as unknown as Touch],
      });
      fireEvent.touchMove(document, {
        touches: [{ clientX: 460 } as unknown as Touch],
      });

      act(() => {
        rafCallbacks.forEach((cb) => cb(0));
      });
      expect(mockStoreState.setRightPaneWidth).toHaveBeenCalledTimes(1);
      // startWidth (400) + delta (500-460=40) = 440
      expect(mockStoreState.setRightPaneWidth).toHaveBeenCalledWith(440);

      requestAnimationFrameSpy.mockRestore();
    });
  });

  describe("active resize lifecycle", () => {
    afterEach(() => {
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
      vi.restoreAllMocks();
    });

    const renderBothHandles = () => {
      mockStoreState.sessionRailOpen = true;
      mockStoreState.rightPaneOpen = true;
      mockStoreState.sessionRailWidth = 280;
      mockStoreState.rightPaneWidth = 320;
      return render(
        <BrowserRouter>
          <ChatShell />
        </BrowserRouter>
      );
    };

    const mockAnimationFrames = () => {
      const callbacks: FrameRequestCallback[] = [];
      const requestSpy = vi
        .spyOn(window, "requestAnimationFrame")
        .mockImplementation((callback) => {
          callbacks.push(callback);
          return callbacks.length;
        });
      const cancelSpy = vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
      return { callbacks, requestSpy, cancelSpy };
    };

    it("cancels a pending touch frame on touchcancel and restores captured body styles", () => {
      const { callbacks, cancelSpy } = mockAnimationFrames();
      document.body.style.cursor = "wait";
      document.body.style.userSelect = "text";
      renderBothHandles();

      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      fireEvent.touchStart(handle, {
        touches: [{ clientX: 200 } as unknown as Touch],
      });
      fireEvent.touchMove(document, {
        touches: [{ clientX: 240 } as unknown as Touch],
      });
      fireEvent.touchCancel(document);

      expect(cancelSpy).toHaveBeenCalledTimes(1);
      expect(document.body.style.cursor).toBe("wait");
      expect(document.body.style.userSelect).toBe("text");

      act(() => {
        callbacks.forEach((callback) => callback(0));
      });
      expect(mockStoreState.setSessionRailWidth).not.toHaveBeenCalled();
    });

    it("cancels an active touch drag on unmount without allowing a stale frame to update", () => {
      const { callbacks, cancelSpy } = mockAnimationFrames();
      document.body.style.cursor = "crosshair";
      document.body.style.userSelect = "contain";
      const { unmount } = renderBothHandles();

      const handle = screen.getByRole("separator", { name: "Resize details panel" });
      fireEvent.touchStart(handle, {
        touches: [{ clientX: 500 } as unknown as Touch],
      });
      fireEvent.touchMove(document, {
        touches: [{ clientX: 460 } as unknown as Touch],
      });
      const dragFrameId = callbacks.length;
      unmount();

      expect(cancelSpy).toHaveBeenCalledWith(dragFrameId);
      expect(document.body.style.cursor).toBe("crosshair");
      expect(document.body.style.userSelect).toBe("contain");

      act(() => {
        callbacks.forEach((callback) => callback(0));
      });
      expect(mockStoreState.setRightPaneWidth).not.toHaveBeenCalled();
    });

    it("replaces a touch drag with a cross-handle mouse drag and makes old callbacks inert", () => {
      const { callbacks } = mockAnimationFrames();
      renderBothHandles();

      const sessionHandle = screen.getByRole("separator", { name: "Resize session panel" });
      const detailsHandle = screen.getByRole("separator", { name: "Resize details panel" });
      fireEvent.touchStart(sessionHandle, {
        touches: [{ clientX: 200 } as unknown as Touch],
      });
      fireEvent.touchMove(document, {
        touches: [{ clientX: 240 } as unknown as Touch],
      });

      fireEvent.mouseDown(detailsHandle, { clientX: 500 });
      fireEvent.touchMove(document, {
        touches: [{ clientX: 300 } as unknown as Touch],
      });
      fireEvent.mouseMove(document, { clientX: 460 });

      act(() => {
        callbacks.forEach((callback) => callback(0));
      });
      expect(mockStoreState.setSessionRailWidth).not.toHaveBeenCalled();
      expect(mockStoreState.setRightPaneWidth).toHaveBeenCalledTimes(1);
      expect(mockStoreState.setRightPaneWidth).toHaveBeenCalledWith(360);

      fireEvent.mouseUp(document);
    });

    it("replaces a same-handle mouse drag instead of running both listener sets", () => {
      const { callbacks } = mockAnimationFrames();
      renderBothHandles();

      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      fireEvent.mouseDown(handle, { clientX: 100 });
      fireEvent.mouseMove(document, { clientX: 120 });
      fireEvent.mouseDown(handle, { clientX: 200 });
      fireEvent.mouseMove(document, { clientX: 250 });

      act(() => {
        callbacks.forEach((callback) => callback(0));
      });
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledTimes(1);
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledWith(330);

      fireEvent.mouseUp(document);
    });

    it("flushes a pending touch width exactly once on normal touchend", () => {
      const { callbacks, cancelSpy } = mockAnimationFrames();
      renderBothHandles();

      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      fireEvent.touchStart(handle, {
        touches: [{ clientX: 200 } as unknown as Touch],
      });
      fireEvent.touchMove(document, {
        touches: [{ clientX: 240 } as unknown as Touch],
      });
      fireEvent.touchEnd(document);

      expect(cancelSpy).toHaveBeenCalledTimes(1);
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledTimes(1);
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledWith(320);

      act(() => {
        callbacks.forEach((callback) => callback(0));
      });
      expect(mockStoreState.setSessionRailWidth).toHaveBeenCalledTimes(1);
    });

    it("terminates a one-touch drag when it becomes multi-touch", () => {
      const { callbacks } = mockAnimationFrames();
      document.body.style.cursor = "help";
      document.body.style.userSelect = "auto";
      renderBothHandles();

      const handle = screen.getByRole("separator", { name: "Resize session panel" });
      fireEvent.touchStart(handle, {
        touches: [{ clientX: 200 } as unknown as Touch],
      });
      fireEvent.touchMove(document, {
        touches: [
          { clientX: 220 } as unknown as Touch,
          { clientX: 260 } as unknown as Touch,
        ],
      });

      expect(document.body.style.cursor).toBe("help");
      expect(document.body.style.userSelect).toBe("auto");

      fireEvent.touchMove(document, {
        touches: [{ clientX: 300 } as unknown as Touch],
      });
      act(() => {
        callbacks.forEach((callback) => callback(0));
      });
      expect(mockStoreState.setSessionRailWidth).not.toHaveBeenCalled();
    });
  });
});

// =============================================================================
// Issue #507 — ChatShell session load regressions
// =============================================================================
describe("ChatShell session load — late fetch supersession (UI-001)", () => {
  it("a stale in-flight transcript fetch never overwrites a newer selection", async () => {
    const { useChatStore } = await import("@/stores/useChatStore");
    // Deferred fetch results: session 1's fetch resolves LAST (the stale one).
    let resolveFetch1!: (detail: { messages: unknown[] }) => void;
    let resolveFetch2!: (detail: { messages: unknown[] }) => void;
    const fetch1 = new Promise<{ messages: unknown[] }>((resolve) => {
      resolveFetch1 = resolve;
    });
    const fetch2 = new Promise<{ messages: unknown[] }>((resolve) => {
      resolveFetch2 = resolve;
    });
    chatShellGetChatSession
      .mockClear()
      .mockReturnValueOnce(fetch1)
      .mockReturnValueOnce(fetch2);

    useChatStore.setState({
      activeChatId: null,
      messageIds: [],
      messagesById: {},
      streamingMessageId: null,
      isStreaming: false,
      abortFn: null,
    });

    window.history.pushState({}, "", "/chat/1");
    render(
      <BrowserRouter>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatShell />} />
        </Routes>
      </BrowserRouter>
    );
    await waitFor(() => {
      expect(chatShellGetChatSession).toHaveBeenCalledTimes(1);
    });
    expect(chatShellGetChatSession).toHaveBeenLastCalledWith(1);

    // Switch to session 2 while fetch 1 is still pending.
    act(() => {
      window.history.pushState({}, "", "/chat/2");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await waitFor(() => {
      expect(chatShellGetChatSession).toHaveBeenCalledTimes(2);
    });
    expect(chatShellGetChatSession).toHaveBeenLastCalledWith(2);

    // The newer fetch resolves first and loads its transcript...
    await act(async () => {
      resolveFetch2({
        messages: [{ id: 21, role: "user", content: "session two", created_at: "2026-05-12T00:00:00Z" }],
      });
    });
    await waitFor(() => {
      expect(useChatStore.getState().activeChatId).toBe("2");
    });
    expect(useChatStore.getState().messageIds).toEqual(["21"]);

    // ...then the STALE fetch resolves and must be dropped (UI-001).
    await act(async () => {
      resolveFetch1({
        messages: [{ id: 11, role: "user", content: "session one", created_at: "2026-05-11T00:00:00Z" }],
      });
      // Flush microtasks so a wrongly-armed load would have landed.
      await Promise.resolve();
    });

    const state = useChatStore.getState();
    expect(state.activeChatId).toBe("2");
    expect(state.messageIds).toEqual(["21"]);
    expect(state.messagesById["11"]).toBeUndefined();
    expect(state.messagesById["21"]?.content).toBe("session two");

    // Restore the URL for any test that follows.
    window.history.pushState({}, "", "/");
  });
});

// =============================================================================
// Issue #508 WU-12 — evidence drawer non-modality, Escape focus restore,
// evidence-selection reset matrix
// =============================================================================
const freshShellState = () => ({
  ...mockStoreState,
  rightPaneOpen: false,
  evidenceReturnFocusId: null as string | null,
  closeRightPane: vi.fn(),
  resetEvidenceSelection: vi.fn(),
  getState: () => mockStoreState,
});

describe("Evidence drawer non-modality + Escape focus restore (issue #508 WU-12)", () => {
  beforeEach(() => {
    matchMediaMatches = false;
    Object.assign(mockStoreState, freshShellState());
  });

  const flushAnimationFrames = () =>
    act(async () => {
      await new Promise((resolve) => requestAnimationFrame(resolve));
    });

  it("mounts the evidence bottom sheet non-modal with no overlay, a visible Evidence title, and the composer still focusable", () => {
    matchMediaMatches = true; // below-lg viewport: the drawer Sheet is mounted
    mockStoreState.rightPaneOpen = true;

    render(
      <BrowserRouter>
        <ChatShell />
      </BrowserRouter>
    );

    const bottom = Array.from(document.querySelectorAll("[data-testid='sheet-content']")).find(
      (el) => el.getAttribute("data-side") === "bottom"
    );
    expect(bottom).toBeDefined();
    expect(bottom!.getAttribute("data-overlay")).toBe("false");
    expect(bottom!.closest("[data-testid='sheet-mock']")!.getAttribute("data-modal")).toBe("false");

    const title = Array.from(bottom!.querySelectorAll("[data-testid='sheet-title']")).find(
      (t) => t.textContent === "Evidence"
    );
    expect(title).toBeDefined();

    // Non-modal: the composer remains focusable while the drawer is open.
    const composer = document.querySelector("textarea");
    expect(composer).not.toBeNull();
    act(() => {
      (composer as HTMLElement).focus();
    });
    expect(document.activeElement).toBe(composer);
  });

  // NOTE (#1060): this drives the window-level Escape handler directly. On the
  // mobile (Radix Sheet) path real Radix consumes Escape at document-capture
  // and calls the sheet's own onEscapeKeyDown instead; that path is covered by
  // the onEscapeKeyDown test below and, against the real primitive, by
  // frontend/e2e/k08-evidence-sheet-snap.spec.ts (the mocked Sheet here does
  // not model that consumption).
  it("Escape closes the pane and restores focus to the citation chip anchor", async () => {
    matchMediaMatches = true;
    mockStoreState.rightPaneOpen = true;
    mockStoreState.evidenceReturnFocusId = "msg-9";

    render(
      <BrowserRouter>
        <ChatShell />
      </BrowserRouter>
    );

    const chip = document.createElement("span");
    chip.setAttribute("data-citation-chip-message", "msg-9");
    chip.tabIndex = -1;
    document.body.appendChild(chip);

    fireEvent.keyDown(window, { key: "Escape" });
    expect(mockStoreState.closeRightPane).toHaveBeenCalledTimes(1);

    await flushAnimationFrames();
    expect(document.activeElement).toBe(chip);
    document.body.removeChild(chip);
  });

  it("the mobile sheet's own Radix escape path closes the pane and restores chip focus (issue #1060)", async () => {
    matchMediaMatches = true;
    mockStoreState.rightPaneOpen = true;
    mockStoreState.evidenceReturnFocusId = "msg-9";

    render(
      <BrowserRouter>
        <ChatShell />
      </BrowserRouter>
    );

    const chip = document.createElement("span");
    chip.setAttribute("data-citation-chip-message", "msg-9");
    chip.tabIndex = -1;
    document.body.appendChild(chip);

    // Radix's DismissableLayer consumes Escape at document-capture with
    // preventDefault() BEFORE ChatShell's window-level listener, so while
    // the sheet is mounted the window path never fires (issue #1060). Drive
    // the sheet's own onEscapeKeyDown exactly as Radix does.
    const bottom = Array.from(document.querySelectorAll("[data-testid='sheet-content']")).find(
      (el) => el.getAttribute("data-side") === "bottom"
    );
    const onEscapeKeyDown = (bottom as unknown as {
      onEscapeKeyDown?: (event: { preventDefault: () => void }) => void;
    }).onEscapeKeyDown;
    expect(onEscapeKeyDown).toBeInstanceOf(Function);

    const event = { preventDefault: vi.fn() };
    act(() => {
      onEscapeKeyDown!(event);
    });
    // The handler consumes the event (standing Radix's own dismiss down)
    // and drives the shared close-and-restore path itself.
    expect(event.preventDefault).toHaveBeenCalledTimes(1);
    expect(mockStoreState.closeRightPane).toHaveBeenCalledTimes(1);

    await flushAnimationFrames();
    expect(document.activeElement).toBe(chip);
    document.body.removeChild(chip);
  });

  it("Escape with no matching chip focuses the pane toggle button", async () => {
    matchMediaMatches = true;
    mockStoreState.rightPaneOpen = true;
    mockStoreState.evidenceReturnFocusId = "msg-404"; // no such chip in the DOM

    render(
      <BrowserRouter>
        <ChatShell />
      </BrowserRouter>
    );

    fireEvent.keyDown(window, { key: "Escape" });
    expect(mockStoreState.closeRightPane).toHaveBeenCalledTimes(1);

    await flushAnimationFrames();
    expect(document.activeElement).toBe(screen.getByLabelText("Hide details panel"));
  });

  it("restores focus to the CURRENT chip node after a mid-stream chip key swap", async () => {
    matchMediaMatches = true;
    mockStoreState.rightPaneOpen = true;
    mockStoreState.evidenceReturnFocusId = "msg-1";

    const { rerender } = render(
      <BrowserRouter>
        <ChatShell />
      </BrowserRouter>
    );

    const chipV1 = document.createElement("span");
    chipV1.setAttribute("data-citation-chip-message", "msg-1");
    chipV1.tabIndex = -1;
    document.body.appendChild(chipV1);

    // Simulate the chip re-rendering with a new React key mid-stream: the old
    // DOM node is replaced by a new one carrying the same anchor attribute.
    rerender(
      <BrowserRouter>
        <ChatShell />
      </BrowserRouter>
    );
    const chipV2 = document.createElement("span");
    chipV2.setAttribute("data-citation-chip-message", "msg-1");
    chipV2.tabIndex = -1;
    document.body.replaceChild(chipV2, chipV1);

    fireEvent.keyDown(window, { key: "Escape" });
    await flushAnimationFrames();
    expect(document.activeElement).toBe(chipV2);
    expect(document.activeElement).not.toBe(chipV1);
    document.body.removeChild(chipV2);
  });

  it("does not close the pane when Escape was already handled (defaultPrevented)", () => {
    // SessionRail's rename input preventDefaults Escape to signal that the
    // event was consumed; the pane handler must stand down (review PRR-009).
    matchMediaMatches = true;
    mockStoreState.rightPaneOpen = true;

    render(
      <BrowserRouter>
        <ChatShell />
      </BrowserRouter>
    );

    const handled = new KeyboardEvent("keydown", { key: "Escape", cancelable: true });
    handled.preventDefault();
    window.dispatchEvent(handled);

    expect(mockStoreState.closeRightPane).not.toHaveBeenCalled();
  });

  it("ignores Escape while the pane is closed", () => {
    matchMediaMatches = true;
    mockStoreState.rightPaneOpen = false;

    render(
      <BrowserRouter>
        <ChatShell />
      </BrowserRouter>
    );

    fireEvent.keyDown(window, { key: "Escape" });
    expect(mockStoreState.closeRightPane).not.toHaveBeenCalled();
  });
});

describe("Evidence selection reset matrix (issue #508 R3-2)", () => {
  const renderAtRoute = (ui: React.ReactElement) =>
    render(
      <BrowserRouter>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatShell />} />
          <Route path="/" element={<ChatShell />} />
        </Routes>
      </BrowserRouter>
    );

  beforeEach(async () => {
    Object.assign(mockStoreState, freshShellState());
    chatShellGetChatSession.mockClear();
    const { useChatStore } = await import("@/stores/useChatStore");
    useChatStore.setState({
      activeChatId: null,
      messageIds: [],
      messagesById: {},
      streamingMessageId: null,
      isStreaming: false,
      abortFn: null,
    });
  });

  it("resets the evidence selection when the session changes to a different id", async () => {
    window.history.pushState({}, "", "/chat/1");
    renderAtRoute(<ChatShell />);
    await waitFor(() => {
      expect(mockStoreState.resetEvidenceSelection).toHaveBeenCalledTimes(1);
    });

    act(() => {
      window.history.pushState({}, "", "/chat/2");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await waitFor(() => {
      expect(mockStoreState.resetEvidenceSelection).toHaveBeenCalledTimes(2);
    });

    window.history.pushState({}, "", "/");
  });

  it("resets the evidence selection when starting a new chat", async () => {
    window.history.pushState({}, "", "/chat/1");
    renderAtRoute(<ChatShell />);
    await waitFor(() => {
      expect(mockStoreState.resetEvidenceSelection).toHaveBeenCalledTimes(1);
    });

    act(() => {
      window.history.pushState({}, "", "/");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await waitFor(() => {
      expect(mockStoreState.resetEvidenceSelection).toHaveBeenCalledTimes(2);
    });
  });

  it("does NOT reset when the loaded session id is already active (same-id load)", async () => {
    const { useChatStore } = await import("@/stores/useChatStore");
    useChatStore.setState({ activeChatId: "1" });
    window.history.pushState({}, "", "/chat/1");
    renderAtRoute(<ChatShell />);

    // Same-id: no fetch is even issued and no reset happens.
    await act(async () => {
      await Promise.resolve();
    });
    expect(chatShellGetChatSession).not.toHaveBeenCalled();
    expect(mockStoreState.resetEvidenceSelection).not.toHaveBeenCalled();

    window.history.pushState({}, "", "/");
  });

  it("does NOT reset on clearMessages (same-session wipe)", async () => {
    const { useChatStore } = await import("@/stores/useChatStore");
    renderAtRoute(<ChatShell />);
    await act(async () => {
      await Promise.resolve();
    });
    const baseline = (mockStoreState.resetEvidenceSelection as ReturnType<typeof vi.fn>).mock.calls.length;

    act(() => {
      useChatStore.getState().clearMessages();
    });
    expect((mockStoreState.resetEvidenceSelection as ReturnType<typeof vi.fn>).mock.calls.length).toBe(baseline);
  });
});
