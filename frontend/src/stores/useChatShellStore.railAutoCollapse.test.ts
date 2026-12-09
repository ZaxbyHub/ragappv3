// Issue #1256 (U-05) — Design 4: opening the evidence pane at 1024-1599px
// auto-collapses the session rail; closing the pane restores it unless the
// user changed the rail meanwhile. At >=1600px and below 1024px nothing
// changes, and no pane width constant moves (#808/#1154 own those).
import { describe, it, expect, beforeEach, afterAll, vi } from "vitest";

const originalInnerWidth = window.innerWidth;

const setInnerWidth = (width: number) => {
  Object.defineProperty(window, "innerWidth", {
    writable: true,
    configurable: true,
    value: width,
  });
};

/** Fresh store module, created at `width` (the rail default reads it). */
async function freshStore(width: number) {
  setInnerWidth(width);
  vi.resetModules();
  const { useChatShellStore } = await import("./useChatShellStore");
  return useChatShellStore;
}

describe("useChatShellStore rail auto-collapse (issue #1256)", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterAll(() => {
    setInnerWidth(originalInnerWidth);
  });

  it("opening the evidence pane below 1600px collapses the session rail and closing restores it", async () => {
    // openRightPane / closeRightPane
    const store = await freshStore(1440);
    expect(store.getState().sessionRailOpen).toBe(true);

    store.getState().openRightPane();
    expect(store.getState().rightPaneOpen).toBe(true);
    expect(store.getState().sessionRailOpen).toBe(false);

    store.getState().closeRightPane();
    expect(store.getState().rightPaneOpen).toBe(false);
    expect(store.getState().sessionRailOpen).toBe(true);

    // toggleRightPane (the header "Show details panel" control) delegates to
    // the same rule in both directions.
    store.getState().toggleRightPane();
    expect(store.getState().rightPaneOpen).toBe(true);
    expect(store.getState().sessionRailOpen).toBe(false);

    store.getState().toggleRightPane();
    expect(store.getState().rightPaneOpen).toBe(false);
    expect(store.getState().sessionRailOpen).toBe(true);

    // The lower bound of the band (1024, lg) applies the rule too.
    const lgStore = await freshStore(1024);
    expect(lgStore.getState().sessionRailOpen).toBe(true);
    lgStore.getState().openRightPane();
    expect(lgStore.getState().sessionRailOpen).toBe(false);
    lgStore.getState().closeRightPane();
    expect(lgStore.getState().sessionRailOpen).toBe(true);
  });

  it("a manual rail toggle while auto-collapsed is never overridden on close", async () => {
    const store = await freshStore(1440);
    store.getState().openRightPane();
    expect(store.getState().sessionRailOpen).toBe(false);

    // The user reopens and then closes the rail while the pane is open.
    store.getState().toggleSessionRail();
    expect(store.getState().sessionRailOpen).toBe(true);
    store.getState().toggleSessionRail();
    expect(store.getState().sessionRailOpen).toBe(false);

    store.getState().closeRightPane();
    expect(store.getState().rightPaneOpen).toBe(false);
    expect(store.getState().sessionRailOpen).toBe(false);

    // Same intent rule through the explicit open/close rail actions: a rail
    // the user reopened stays open, and a later pane re-open (e.g. another
    // citation click while the pane is already open) does not re-collapse it.
    const store2 = await freshStore(1440);
    store2.getState().openRightPane();
    store2.getState().openSessionRail();
    store2.getState().openRightPane();
    expect(store2.getState().sessionRailOpen).toBe(true);
    store2.getState().closeRightPane();
    expect(store2.getState().sessionRailOpen).toBe(true);

    const store3 = await freshStore(1440);
    store3.getState().openRightPane();
    store3.getState().openSessionRail();
    store3.getState().closeSessionRail();
    store3.getState().closeRightPane();
    expect(store3.getState().sessionRailOpen).toBe(false);
  });

  it("at 1600px and wider, and at 900px, the rail and pane width are untouched", async () => {
    for (const width of [1600, 2560]) {
      const store = await freshStore(width);
      expect(store.getState().sessionRailOpen).toBe(true);
      const widthBefore = store.getState().rightPaneWidth;

      store.getState().openRightPane();
      expect(store.getState().rightPaneOpen).toBe(true);
      expect(store.getState().sessionRailOpen).toBe(true);
      expect(store.getState().rightPaneWidth).toBe(widthBefore);

      store.getState().closeRightPane();
      expect(store.getState().sessionRailOpen).toBe(true);
      expect(store.getState().rightPaneWidth).toBe(widthBefore);
    }

    // Below lg the rail is not a desktop column: whatever its state, opening
    // the pane leaves it alone (default closed, and a user-opened rail).
    const narrow = await freshStore(900);
    expect(narrow.getState().sessionRailOpen).toBe(false);
    narrow.getState().openRightPane();
    expect(narrow.getState().sessionRailOpen).toBe(false);
    narrow.getState().closeRightPane();
    expect(narrow.getState().sessionRailOpen).toBe(false);

    narrow.getState().openSessionRail();
    narrow.getState().openRightPane();
    expect(narrow.getState().rightPaneOpen).toBe(true);
    expect(narrow.getState().sessionRailOpen).toBe(true);
    narrow.getState().closeRightPane();
    expect(narrow.getState().sessionRailOpen).toBe(true);
  });
});
