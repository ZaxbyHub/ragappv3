// frontend/src/lib/shortcutBindings.collisions.issue1254.test.ts
// Review F-002 (PR #1263, issue #1254):
//   (a) A persisted binding equal to ANOTHER rebindable id's effective combo
//       is dropped at read time, so no combo has two owners. The motivating
//       case is a pre-#1254 `showShortcuts: "Ctrl+/"`, which the old capture
//       allowed and which collides with the new focusSearch default.
//   (b) comboFromEvent never reports AltGr input as a Ctrl chord.
//
// localStorage: in-memory Map layer over the global vi.fn stubs from
// src/test/setup.ts (shortcutBindings.roundtrip.issue775.test.ts pattern).
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  comboFromEvent,
  effectiveBinding,
  FOCUS_SEARCH_DEFAULT_COMBO,
  loadShortcutBindings,
  saveShortcutBinding,
  SHORTCUT_BINDINGS_STORAGE_KEY,
} from "./shortcutBindings";

describe("review F-002 — persisted binding collisions resolve at read time", () => {
  const storage = new Map<string, string>();
  const persist = (bindings: Record<string, string>) =>
    storage.set(SHORTCUT_BINDINGS_STORAGE_KEY, JSON.stringify(bindings));

  beforeEach(() => {
    vi.clearAllMocks();
    storage.clear();
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => storage.get(key) ?? null);
    vi.mocked(localStorage.setItem).mockImplementation((key: string, value: string) => {
      storage.set(key, value);
    });
    vi.mocked(localStorage.removeItem).mockImplementation((key: string) => {
      storage.delete(key);
    });
  });

  it("drops a legacy showShortcuts binding that equals the focusSearch default", () => {
    persist({ showShortcuts: "Ctrl+/" });
    expect(loadShortcutBindings()).toEqual({});
    expect(effectiveBinding("showShortcuts", "?")).toBe("?");
    expect(effectiveBinding("focusSearch", FOCUS_SEARCH_DEFAULT_COMBO)).toBe("Ctrl+/");
  });

  it("drops a persisted focusSearch binding that equals the showShortcuts default", () => {
    persist({ focusSearch: "?" });
    expect(loadShortcutBindings()).toEqual({});
  });

  it("drops BOTH persisted bindings when they hold the same combo (order-independent)", () => {
    persist({ focusSearch: "F9", showShortcuts: "F9" });
    expect(loadShortcutBindings()).toEqual({});
    persist({ showShortcuts: "F9", focusSearch: "F9" });
    expect(loadShortcutBindings()).toEqual({});
  });

  it("keeps non-colliding bindings, including a full swap of the two defaults", () => {
    persist({ focusSearch: "?", showShortcuts: "Ctrl+/" });
    expect(loadShortcutBindings()).toEqual({ focusSearch: "?", showShortcuts: "Ctrl+/" });
    persist({ focusSearch: "F9", showShortcuts: "Ctrl+/" });
    expect(loadShortcutBindings()).toEqual({ focusSearch: "F9", showShortcuts: "Ctrl+/" });
  });

  it("ignores ids outside the rebindable set when resolving collisions", () => {
    persist({ legacyUnknown: "Ctrl+/", showShortcuts: "F2" });
    expect(loadShortcutBindings()).toEqual({ legacyUnknown: "Ctrl+/", showShortcuts: "F2" });
  });

  it("the dropped entry does not survive the next write", () => {
    persist({ showShortcuts: "Ctrl+/" });
    saveShortcutBinding("focusSearch", "Ctrl+J");
    expect(JSON.parse(storage.get(SHORTCUT_BINDINGS_STORAGE_KEY) ?? "{}")).toEqual({
      focusSearch: "Ctrl+J",
    });
  });
});

describe("review F-002 — comboFromEvent and AltGr", () => {
  it("Windows AltGr (ctrlKey + altKey) is the typed character, not a Ctrl chord", () => {
    expect(comboFromEvent({ key: "/", ctrlKey: true, altKey: true, metaKey: false })).toBe("/");
  });

  it("the AltGraph modifier state is the typed character, not a Ctrl chord", () => {
    expect(
      comboFromEvent({
        key: "/",
        ctrlKey: true,
        altKey: false,
        metaKey: false,
        getModifierState: (key: string) => key === "AltGraph",
      })
    ).toBe("/");
  });

  it("plain Ctrl and Cmd chords are unchanged", () => {
    expect(comboFromEvent({ key: "/", ctrlKey: true, altKey: false, metaKey: false })).toBe("Ctrl+/");
    expect(
      comboFromEvent({ key: "/", ctrlKey: false, metaKey: true, getModifierState: () => false })
    ).toBe("Ctrl+/");
    expect(comboFromEvent({ key: "k", ctrlKey: true, metaKey: false })).toBe("Ctrl+K");
  });
});
