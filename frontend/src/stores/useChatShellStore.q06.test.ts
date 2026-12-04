import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const RIGHT_PANE_PREFERENCE_KEY = "ragapp_right_pane_open";

function setViewport(width: number): void {
  vi.stubGlobal("innerWidth", width);
  vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
    matches: query === "(min-width: 2560px)" && width >= 2560,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

describe("useChatShellStore wide evidence defaults (#808 AC16-18)", () => {
  beforeEach(() => {
    const values = new Map<string, string>();
    vi.spyOn(window.localStorage, "getItem").mockImplementation((key) => values.get(key) ?? null);
    vi.spyOn(window.localStorage, "setItem").mockImplementation((key, value) => { values.set(key, value); });
    vi.spyOn(window.localStorage, "removeItem").mockImplementation((key) => { values.delete(key); });
    vi.resetModules();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("opens with a viewport-sized pane at 2560px", async () => {
    setViewport(2560);
    const { useChatShellStore } = await import("./useChatShellStore");

    expect(useChatShellStore.getState().rightPaneOpen).toBe(true);
    expect(useChatShellStore.getState().rightPaneWidth).toBe(768);
  });

  it("allows a wide viewport pane to exceed the desktop width cap", async () => {
    setViewport(2560);
    const { useChatShellStore } = await import("./useChatShellStore");

    useChatShellStore.getState().setRightPaneWidth(900);

    expect(useChatShellStore.getState().rightPaneWidth).toBeGreaterThan(600);
  });

  it("keeps the default closed and 400px just below the wide breakpoint", async () => {
    setViewport(2559);
    const { useChatShellStore } = await import("./useChatShellStore");

    expect(useChatShellStore.getState().rightPaneOpen).toBe(false);
    expect(useChatShellStore.getState().rightPaneWidth).toBe(400);
  });

  it("restores an explicitly closed preference on a wide viewport", async () => {
    setViewport(2560);
    let { useChatShellStore } = await import("./useChatShellStore");
    useChatShellStore.getState().toggleRightPane();
    expect(useChatShellStore.getState().rightPaneOpen).toBe(false);
    expect(localStorage.getItem(RIGHT_PANE_PREFERENCE_KEY)).toBe("false");

    vi.resetModules();
    ({ useChatShellStore } = await import("./useChatShellStore"));

    expect(useChatShellStore.getState().rightPaneOpen).toBe(false);
  });

  it("restores an explicitly open preference on a narrower desktop without widening its pane", async () => {
    setViewport(1024);
    let { useChatShellStore } = await import("./useChatShellStore");
    useChatShellStore.getState().toggleRightPane();
    expect(useChatShellStore.getState().rightPaneOpen).toBe(true);

    vi.resetModules();
    ({ useChatShellStore } = await import("./useChatShellStore"));

    expect(useChatShellStore.getState().rightPaneOpen).toBe(true);
    expect(useChatShellStore.getState().rightPaneWidth).toBe(400);
  });
});
