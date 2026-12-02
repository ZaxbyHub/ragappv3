// Issue #775 AC1: the app-shell palette and chat-session search share the
// default Ctrl/Cmd+K combo. Mount both real consumers so one keypress is
// observed at the document boundary and the /chat owner wins deterministically.
//
// AMEND (issue #1254, Design 7): Ctrl/Cmd+K has one meaning on every route,
// so the single /chat action is now "the palette opens" and the session
// search is focused zero times (the one-keypress-one-action count holds).
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { CommandPalette } from "@/components/shared/CommandPalette";
import { ChatSearchInput } from "@/components/chat/SessionRail";

describe("#775 Ctrl-K ownership", () => {
  afterEach(() => {
    cleanup();
    document.body.focus();
  });

  it("settles on exactly one /chat action after one Ctrl-K keypress", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat"]}>
          <CommandPalette />
          <ChatSearchInput value="" onChange={vi.fn()} />
        </MemoryRouter>
      </QueryClientProvider>
    );

    const search = screen.getByRole("textbox", { name: "Search chat sessions" });
    let searchFocusCount = 0;
    search.addEventListener("focus", () => {
      searchFocusCount += 1;
    });
    search.blur();

    fireEvent.keyDown(document.body, { key: "k", code: "KeyK", ctrlKey: true });

    // Wait for the React commit that opens the palette, then check the
    // outcome. vi.waitFor retries until BOTH hold, so it settles on the first
    // poll that sees the dialog: a synchronous second action (the search also
    // claiming Ctrl+K) fails it, but an action delayed past that poll, or a
    // palette that opens and later closes, would not.
    await vi.waitFor(() => {
      expect(searchFocusCount).toBe(0);
      expect(screen.queryByRole("dialog")).not.toBeNull();
    });
  });
});
