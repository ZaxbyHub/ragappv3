import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { captureAuthOwner } from "@/lib/api/auth-lifecycle";
import {
  activateGeneralChatSession,
  beginGeneralChatSignOut,
  finishGeneralChatSignOut,
  generalChatSignOutChannel,
  getIncompleteGeneralChatSignOut,
  subscribeGeneralChatSignOut,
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
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("LoginPage incomplete sign-out feedback", () => {
  it("updates an open page and waits for a pending attempt to become retryable", () => {
    vi.useFakeTimers();
    const owner = captureAuthOwner();
    activateGeneralChatSession(owner, 71);
    render(<MemoryRouter><LoginPage /></MemoryRouter>);
    act(() => { beginGeneralChatSignOut(owner, 71); });
    expect(screen.queryByRole("button", { name: "Retry sign-out" })).toBeNull();
    act(() => { vi.advanceTimersByTime(15_000); });
    expect(screen.getByRole("button", { name: "Retry sign-out" })).toBeTruthy();
  });

  it("does not offer an earlier account's recovery after a new account signs in", () => {
    const owner = captureAuthOwner();
    activateGeneralChatSession(owner, 71);
    const ticket = beginGeneralChatSignOut(owner, 71)!;
    finishGeneralChatSignOut(owner, ticket, false);
    activateGeneralChatSession(owner, 72);
    render(<MemoryRouter><LoginPage /></MemoryRouter>);
    expect(screen.queryByRole("button", { name: "Retry sign-out" })).toBeNull();
  });

  it("shows a failure delivered while the login page is open", () => {
    const owner = captureAuthOwner();
    activateGeneralChatSession(owner, 71);
    const initial = beginGeneralChatSignOut(owner, 71)!;
    finishGeneralChatSignOut(owner, initial, true);
    render(<MemoryRouter><LoginPage /></MemoryRouter>);
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", {
        key: `${generalChatSignOutChannel()}:event:later-attempt`,
        newValue: JSON.stringify({ ...initial, eventId: "later-attempt", type: "account-signout", phase: "final", generalChatRevoked: false }),
      }));
    });
    expect(getIncompleteGeneralChatSignOut(71)?.eventId).toBe("later-attempt");
    expect(screen.getByRole("button", { name: "Retry sign-out" })).toBeTruthy();
  });

  it("shows an unscoped peer failure without offering recovery for an unknown account", () => {
    const owner = captureAuthOwner();
    const epoch = activateGeneralChatSession(owner, 71);
    activateGeneralChatSession(owner, 72);
    render(<MemoryRouter><LoginPage /></MemoryRouter>);
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", {
        key: `${generalChatSignOutChannel()}:event:independent-peer`,
        newValue: JSON.stringify({ type: "account-signout", phase: "final", userId: 71,
          sessionEpoch: epoch, eventId: "independent-peer", generalChatRevoked: false }),
      }));
    });
    expect(screen.getByRole("status").textContent).toContain("in another tab could not be confirmed");
    expect(screen.queryByRole("button", { name: "Retry sign-out" })).toBeNull();
  });

  it("restores an observed peer failure on navigation and clears it after a successful retry", () => {
    const owner = captureAuthOwner();
    const epoch = activateGeneralChatSession(owner, 71);
    const stop = subscribeGeneralChatSignOut(() => {}, owner, 71, "peers");
    window.dispatchEvent(new StorageEvent("storage", {
      key: `${generalChatSignOutChannel()}:event:independent-pending`,
      newValue: JSON.stringify({ type: "account-signout", phase: "pending", userId: 71,
        sessionEpoch: epoch, eventId: "independent-pending", startedAt: Date.now() }),
    }));
    const failure = { type: "account-signout", phase: "final", userId: 71,
      sessionEpoch: epoch, eventId: "peer-before-login", generalChatRevoked: false };
    window.dispatchEvent(new StorageEvent("storage", {
      key: `${generalChatSignOutChannel()}:event:peer-before-login`, newValue: JSON.stringify(failure),
    }));
    stop();
    render(<MemoryRouter><LoginPage /></MemoryRouter>);
    expect(screen.getByRole("status").textContent).toContain("in another tab could not be confirmed");
    expect(screen.queryByRole("button", { name: "Retry sign-out" })).toBeNull();
    act(() => window.dispatchEvent(new StorageEvent("storage", {
      key: `${generalChatSignOutChannel()}:event:peer-retry`,
      newValue: JSON.stringify({ ...failure, eventId: "peer-retry", retryOf: failure.eventId, generalChatRevoked: true }),
    })));
    expect(getIncompleteGeneralChatSignOut(71)?.eventId).toBe("independent-pending");
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry sign-out" })).toBeNull();
  });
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
