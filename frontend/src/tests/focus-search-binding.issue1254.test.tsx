// frontend/src/tests/focus-search-binding.issue1254.test.tsx
// Review F-002 (PR #1263, issue #1254), component level:
//   (a) A legacy persisted `showShortcuts: "Ctrl+/"` no longer gives Ctrl+/
//       two owners: the shortcuts dialog lists no duplicate combo, and the
//       keypress does not open the dialog.
//   (b) Typing "/" via AltGr in the composer does not move focus to the
//       session search (Windows reports AltGr as ctrlKey + altKey).
//   (c) The SessionRail <kbd> hint follows a rebind or reset made in the
//       shortcuts dialog while both are mounted, and a write from another tab
//       (the `storage` event).
//
// localStorage: in-memory Map layer over the global vi.fn stubs from
// src/test/setup.ts (KeyboardShortcuts.rebind.test.tsx pattern).
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";

import { ChatSearchInput } from "@/components/chat/SessionRail";
import {
  KeyboardShortcutsDialog,
  useKeyboardShortcuts,
} from "@/components/shared/KeyboardShortcuts";
import { SHORTCUT_BINDINGS_STORAGE_KEY } from "@/lib/shortcutBindings";

const storage = new Map<string, string>();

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

afterEach(() => {
  cleanup();
  document.body.focus();
});

function renderSearch() {
  const utils = render(<ChatSearchInput value="" onChange={vi.fn()} />);
  const search = screen.getByRole("textbox", { name: "Search chat sessions" });
  Object.defineProperty(search, "checkVisibility", { configurable: true, value: () => true });
  const hint = () => utils.container.querySelector("kbd")?.textContent;
  return { ...utils, search, hint };
}

describe("review F-002a — a legacy showShortcuts Ctrl+/ binding", () => {
  it("the shortcuts dialog shows no duplicate combo and Ctrl+/ does not open it", () => {
    storage.set(SHORTCUT_BINDINGS_STORAGE_KEY, JSON.stringify({ showShortcuts: "Ctrl+/" }));
    render(<KeyboardShortcutsDialog open={true} onOpenChange={vi.fn()} />);

    const dialog = screen.getByRole("dialog");
    const rowFor = (description: string) =>
      Array.from(dialog.querySelectorAll("dl > div")).find((row) =>
        row.querySelector("dd")?.textContent?.includes(description)
      );
    expect(rowFor("Show keyboard shortcuts")?.querySelector("dt")?.textContent).toBe("?");
    expect(rowFor("Focus session search")?.querySelector("dt")?.textContent).toBe("Ctrl/Cmd + /");
    const combos = Array.from(dialog.querySelectorAll("dt")).map((dt) => dt.textContent);
    expect(new Set(combos).size).toBe(combos.length);
    expect(combos).not.toContain("Ctrl+/");
    cleanup();

    const { result } = renderHook(() => useKeyboardShortcuts());
    act(() => {
      fireEvent.keyDown(window, { key: "/", ctrlKey: true });
    });
    expect(result.current.open).toBe(false);
    act(() => {
      fireEvent.keyDown(window, { key: "?", shiftKey: true });
    });
    expect(result.current.open).toBe(true);
  });
});

describe("review F-002b — AltGr in the composer", () => {
  it("typing '/' via AltGr in a textarea does not focus the session search", () => {
    const { search } = renderSearch();
    const composer = document.createElement("textarea");
    document.body.appendChild(composer);
    composer.focus();
    let searchFocused = 0;
    search.addEventListener("focus", () => {
      searchFocused += 1;
    });

    const notCancelled = fireEvent.keyDown(composer, {
      key: "/",
      code: "KeyQ",
      ctrlKey: true,
      altKey: true,
    });

    expect(searchFocused).toBe(0);
    expect(document.activeElement).toBe(composer);
    expect(notCancelled, "the typed '/' must not be swallowed").toBe(true);

    // Control: a real Ctrl+/ chord from the same textarea still focuses it.
    fireEvent.keyDown(composer, { key: "/", code: "Slash", ctrlKey: true });
    expect(searchFocused).toBe(1);
    expect(document.activeElement).toBe(search);
    composer.remove();
  });

  it("with a printable '/' binding, AltGr '/' in a textarea is typing, not the shortcut", () => {
    storage.set(SHORTCUT_BINDINGS_STORAGE_KEY, JSON.stringify({ focusSearch: "/" }));
    const { search } = renderSearch();
    const composer = document.createElement("textarea");
    document.body.appendChild(composer);
    composer.focus();

    const notCancelled = fireEvent.keyDown(composer, { key: "/", ctrlKey: true, altKey: true });

    expect(document.activeElement).toBe(composer);
    expect(notCancelled).toBe(true);
    // Control: outside an editor the printable binding still fires.
    composer.blur();
    fireEvent.keyDown(document.body, { key: "/" });
    expect(document.activeElement).toBe(search);
    composer.remove();
  });
});

describe("review F-002c — the <kbd> hint follows the effective binding", () => {
  it("shows a persisted custom binding at mount", () => {
    storage.set(SHORTCUT_BINDINGS_STORAGE_KEY, JSON.stringify({ focusSearch: "Ctrl+J" }));
    const { hint } = renderSearch();
    expect(hint()).toBe("CtrlJ");
  });

  it("updates while mounted after a rebind and a reset in the shortcuts dialog", () => {
    const { hint } = renderSearch();
    render(<KeyboardShortcutsDialog open={true} onOpenChange={vi.fn()} />);
    expect(hint()).toBe("Ctrl/");

    fireEvent.click(screen.getByRole("button", { name: "Rebind shortcut: Focus session search" }));
    act(() => {
      fireEvent.keyDown(window, { key: "j", ctrlKey: true });
    });
    expect(JSON.parse(storage.get(SHORTCUT_BINDINGS_STORAGE_KEY) ?? "{}")).toEqual({
      focusSearch: "Ctrl+J",
    });
    expect(hint()).toBe("CtrlJ");

    fireEvent.click(screen.getByRole("button", { name: "Reset shortcuts" }));
    expect(hint()).toBe("Ctrl/");
  });

  it("updates on a storage event from another tab", () => {
    const { hint } = renderSearch();
    expect(hint()).toBe("Ctrl/");
    storage.set(SHORTCUT_BINDINGS_STORAGE_KEY, JSON.stringify({ focusSearch: "F7" }));
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: SHORTCUT_BINDINGS_STORAGE_KEY }));
    });
    expect(hint()).toBe("F7");
  });
});
