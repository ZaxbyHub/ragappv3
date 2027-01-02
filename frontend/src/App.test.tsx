import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GeneralChatSignOutFeedback } from "@/components/chat/GeneralChatSignOutFeedback";
import type { GeneralChatSignOutEvent } from "@/lib/general-chat-signout";

const peer = vi.hoisted(() => ({
  userId: 41,
  owner: new AbortController(),
  listener: null as ((event: GeneralChatSignOutEvent) => void) | null,
  remember: vi.fn(), bind: vi.fn(), logout: vi.fn(), persisted: vi.fn(),
  toast: { loading: vi.fn(), error: vi.fn(), success: vi.fn(), dismiss: vi.fn() },
}));
vi.mock("sonner", () => ({ toast: peer.toast }));
vi.mock("@/lib/api/auth-lifecycle", () => ({
  captureAuthOwner: () => peer.owner,
  isCurrentAuthOwner: (owner: AbortController) => peer.owner === owner && !owner.signal.aborted,
}));
vi.mock("@/lib/general-chat-signout", () => ({
  bindGeneralChatSession: peer.bind,
  getIncompleteGeneralChatSignOut: peer.persisted,
  rememberGeneralChatSignOut: peer.remember,
  subscribeGeneralChatSignOut: (callback: (event: GeneralChatSignOutEvent) => void) => {
    peer.listener = callback;
    return () => { peer.listener = null; };
  },
}));
vi.mock("@/stores/useAuthStore", () => {
  const getState = () => ({ user: { id: peer.userId }, logout: peer.logout });
  return { useAuthStore: Object.assign((select: (state: ReturnType<typeof getState>) => unknown) => select(getState()), { getState }) };
});

function Path() {
  return <output>{useLocation().pathname}</output>;
}

function app() {
  return (
    <MemoryRouter basename="/meridian" initialEntries={["/meridian/documents"]}>
      <GeneralChatSignOutFeedback />
      <Path />
    </MemoryRouter>
  );
}

function pending() {
  return { type: "account-signout", phase: "pending", userId: 41, sessionEpoch: "session-41", eventId: "logout-41" } as const;
}

describe("General Chat sign-out feedback in the app shell", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    peer.userId = 41;
    peer.owner = new AbortController();
    peer.persisted.mockReturnValue(null);
    peer.logout.mockResolvedValue(undefined);
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it("offers a retry if the sender disappears and accepts a late confirmation", () => {
    render(app());
    expect(peer.bind).toHaveBeenCalledWith(peer.owner, 41);
    act(() => peer.listener?.(pending()));
    expect(peer.toast.loading).toHaveBeenCalledOnce();
    const notice = { id: "general-chat-signout-41", position: "top-center" };
    expect(peer.toast.loading.mock.calls[0][1]).toMatchObject(notice);
    act(() => { vi.advanceTimersByTime(15_000); });
    expect(peer.toast.error).toHaveBeenCalledWith(
      expect.stringContaining("could not be confirmed"),
      expect.objectContaining({ ...notice, duration: Infinity, action: expect.objectContaining({ label: "Retry sign-out" }) }),
    );
    act(() => peer.listener?.({ ...pending(), phase: "final", generalChatRevoked: true }));
    expect(peer.toast.success).toHaveBeenCalledOnce();
    expect(peer.toast.success.mock.calls[0][1]).toMatchObject({ ...notice, duration: Infinity });
    expect(peer.logout).not.toHaveBeenCalled();
  });

  it("restores an incomplete notice on a route opened after the peer event", () => {
    peer.persisted.mockReturnValue({ ...pending(), status: "incomplete" });
    render(app());
    expect(peer.persisted).toHaveBeenCalledWith(41);
    expect(peer.toast.error).toHaveBeenCalledWith(
      expect.stringContaining("could not be confirmed"),
      expect.objectContaining({ action: expect.objectContaining({ label: "Retry sign-out" }) }),
    );
  });

  it("cancels the pending notice and cannot act on the next account", () => {
    const view = render(app());
    act(() => peer.listener?.(pending()));
    act(() => peer.listener?.({ ...pending(), phase: "final", generalChatRevoked: true }));
    const action = peer.toast.success.mock.calls[0][1].action;
    act(() => { vi.advanceTimersByTime(15_000); });
    expect(peer.toast.error).not.toHaveBeenCalled();
    peer.userId = 42;
    view.rerender(app());
    expect(peer.toast.dismiss).toHaveBeenCalledWith("general-chat-signout-41");
    act(() => action.onClick());
    expect(peer.logout).not.toHaveBeenCalled();
    act(() => peer.listener?.(pending()));
    expect(peer.toast.loading).toHaveBeenCalledOnce();
  });

  it("retries unconfirmed revocation and navigates through the deployment router once", async () => {
    render(app());
    act(() => peer.listener?.({ ...pending(), phase: "final", generalChatRevoked: false }));
    await act(async () => { peer.toast.error.mock.calls[0][1].action.onClick(); });
    expect(peer.logout).toHaveBeenCalledOnce();
    expect(screen.getByText("/login")).toBeTruthy();
  });

  it("drops a pending outcome when a new login starts", () => {
    render(app());
    peer.bind.mockClear();
    act(() => peer.listener?.(pending()));
    act(() => peer.listener?.({ ...pending(), phase: "session-started", sessionEpoch: "fresh-session" }));
    act(() => { vi.advanceTimersByTime(15_000); });
    expect(peer.toast.error).not.toHaveBeenCalled();
    expect(peer.bind).toHaveBeenCalledWith(peer.owner, 41);
  });
});
