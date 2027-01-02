import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { captureAuthOwner } from "@/lib/api/auth-lifecycle";
import {
  activateGeneralChatSession,
  beginGeneralChatSignOut,
  finishGeneralChatSignOut,
  getIncompleteGeneralChatSignOut,
} from "@/lib/general-chat-signout";
import LoginPage from "./LoginPage";

const mocks = vi.hoisted(() => ({
  login: vi.fn(),
  logout: vi.fn(),
  init: vi.fn(),
}));

vi.mock("@/stores/useAuthStore", () => {
  const state = {
    login: mocks.login,
    logout: mocks.logout,
    init: mocks.init,
    needsSetup: false,
    isLoading: false,
    authMode: "jwt",
    initializationFailed: false,
  };
  const useAuthStore = (selector?: (value: typeof state) => unknown) => selector ? selector(state) : state;
  return { useAuthStore: Object.assign(useAuthStore, { getState: () => state }) };
});

afterEach(() => {
  activateGeneralChatSession(captureAuthOwner(), 71);
  localStorage.clear();
  vi.clearAllMocks();
});

describe("LoginPage incomplete sign-out feedback", () => {
  it("keeps the incomplete outcome visible and offers recovery across login page remounts", async () => {
    const owner = captureAuthOwner();
    activateGeneralChatSession(owner, 71);
    const signedIn = render(<MemoryRouter><LoginPage /></MemoryRouter>);
    expect(screen.queryByRole("button", { name: "Retry sign-out" })).toBeNull();
    signedIn.unmount();
    const ticket = beginGeneralChatSignOut(owner, 71)!;
    finishGeneralChatSignOut(owner, ticket, false);
    expect(getIncompleteGeneralChatSignOut(71)).toEqual({ ...ticket, status: "incomplete" });
    mocks.logout.mockResolvedValue({ generalChatRevoked: false });
    render(<MemoryRouter><LoginPage /></MemoryRouter>);

    expect(screen.getByRole("alert").textContent).toContain(
      "General Chat sign-out could not be confirmed. Existing sessions may still be active.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry sign-out" }));

    await waitFor(() => expect(mocks.logout).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("alert")).toBeTruthy();
  });
});
