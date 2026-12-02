// frontend/src/tests/ctrl-k-single-meaning.test.tsx
// Issue #1254 (U-15, Design 7): Ctrl/Cmd+K has ONE meaning on every route —
// it toggles the command palette, including while the chat session search is
// visible. Focus-session-search moved to the new default Ctrl/Cmd+/, a legacy
// persisted `focusSearch: "Ctrl+K"` is ignored at read time (its holder falls
// back to the new default), and the search's <kbd> hint shows the effective
// binding instead of a literal "Ctrl K". #775's invariant — one keypress, one
// action — holds by construction.
//
// Harness: the ctrl-k-ownership.l04.test.tsx pairing (real CommandPalette and
// real ChatSearchInput under a MemoryRouter + QueryClientProvider), keypresses
// dispatched once on document.body so both the document- and window-level
// listeners see them.
//
// localStorage (review F-006 / LT-01): an in-memory Map layer over the global
// vi.fn stubs from src/test/setup.ts, so the legacy-binding leg really
// persists `focusSearch: "Ctrl+K"` and fails if the read guard regresses.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { CommandPalette } from "@/components/shared/CommandPalette";
import { ChatSearchInput } from "@/components/chat/SessionRail";
import {
  loadShortcutBindings,
  SHORTCUT_BINDINGS_STORAGE_KEY,
} from "@/lib/shortcutBindings";

function renderPair() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/chat"]}>
        <CommandPalette />
        <ChatSearchInput value="" onChange={vi.fn()} />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const search = screen.getByRole("textbox", { name: "Search chat sessions" });
  // The search is VISIBLE (a real browser's checkVisibility would say so).
  Object.defineProperty(search, "checkVisibility", {
    configurable: true,
    value: () => true,
  });
  let focusCount = 0;
  search.addEventListener("focus", () => {
    focusCount += 1;
  });
  search.blur();
  return { ...utils, search, focusCount: () => focusCount };
}

describe("issue #1254 — one meaning for Ctrl/Cmd+K", () => {
  const storage = new Map<string, string>();

  beforeEach(() => {
    storage.clear();
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => storage.get(key) ?? null);
    vi.mocked(localStorage.setItem).mockImplementation((key: string, value: string) => {
      storage.set(key, value);
    });
    vi.mocked(localStorage.removeItem).mockImplementation((key: string) => {
      storage.delete(key);
    });
    window.localStorage.removeItem(SHORTCUT_BINDINGS_STORAGE_KEY);
  });

  afterEach(() => {
    cleanup();
    window.localStorage.removeItem(SHORTCUT_BINDINGS_STORAGE_KEY);
    document.body.focus();
  });

  it("control-K opens the command palette even while the session search is visible", async () => {
    const { focusCount } = renderPair();

    fireEvent.keyDown(document.body, { key: "k", code: "KeyK", ctrlKey: true });

    await vi.waitFor(() => {
      expect(screen.getByRole("dialog")).toBeInTheDocument();
    });
    expect(screen.getByRole("textbox", { name: "Search commands" })).toBeInTheDocument();
    expect(focusCount(), "the session search must not claim Ctrl+K").toBe(0);
  });

  it("session search uses control-slash and ignores a legacy control-K binding", async () => {
    // (1) No persisted bindings: the new default Ctrl+/ focuses the search.
    {
      const { container, search, focusCount } = renderPair();
      expect(container.querySelector("kbd")?.textContent).toBe("Ctrl/");
      expect(container.querySelector("kbd")?.textContent).not.toBe("CtrlK");

      fireEvent.keyDown(document.body, { key: "/", code: "Slash", ctrlKey: true });

      expect(focusCount()).toBe(1);
      expect(document.activeElement).toBe(search);
      expect(screen.queryByRole("dialog")).toBeNull();
      cleanup();
    }

    // (2) A legacy persisted focusSearch: "Ctrl+K" is dead state — dropped at
    // read time, so the holder falls back to the new default.
    window.localStorage.setItem(
      SHORTCUT_BINDINGS_STORAGE_KEY,
      JSON.stringify({ focusSearch: "Ctrl+K" })
    );
    // Non-vacuous: the legacy value really is in storage.
    expect(storage.get(SHORTCUT_BINDINGS_STORAGE_KEY)).toBe('{"focusSearch":"Ctrl+K"}');
    expect(loadShortcutBindings()).not.toHaveProperty("focusSearch");
    {
      const { container, search, focusCount } = renderPair();
      expect(container.querySelector("kbd")?.textContent).toBe("Ctrl/");

      fireEvent.keyDown(document.body, { key: "/", code: "Slash", ctrlKey: true });

      expect(focusCount()).toBe(1);
      expect(document.activeElement).toBe(search);
      expect(screen.queryByRole("dialog")).toBeNull();
    }
  });
});
