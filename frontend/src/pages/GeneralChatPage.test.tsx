import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import GeneralChatPage from "./GeneralChatPage";
import type { AuthOwner } from "@/lib/api/auth-lifecycle";
import type { GeneralChatSignOutEvent } from "@/lib/general-chat-signout";
import { activateGeneralChatSession, beginGeneralChatSignOut, bindGeneralChatSession, rememberGeneralChatSignOut } from "@/lib/general-chat-signout";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  userId: 1 as number | undefined,
  owner: new AbortController(),
  signOutListener: null as ((event: GeneralChatSignOutEvent) => void) | null,
}));
vi.mock("@/lib/api/core", () => ({ apiClient: { get: mocks.get, post: mocks.post } }));
vi.mock("@/lib/api/auth-lifecycle", () => ({ captureAuthOwner: () => mocks.owner as unknown as AuthOwner, isCurrentAuthOwner: () => !mocks.owner.signal.aborted }));
vi.mock("@/lib/general-chat-signout", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/general-chat-signout")>(),
  subscribeGeneralChatSignOut: (listener: (event: GeneralChatSignOutEvent) => void) => {
    mocks.signOutListener = listener;
    return () => {
      if (mocks.signOutListener === listener) mocks.signOutListener = null;
    };
  },
}));
vi.mock("@/stores/useAuthStore", () => ({ useAuthStore: (selector: (state: unknown) => unknown) => selector({ user: { id: mocks.userId } }) }));
vi.mock("@/general/GeneralChat", () => ({ GeneralChat: () => <div>Embedded chat</div> }));

const renderPage = () => render(<MemoryRouter><GeneralChatPage /></MemoryRouter>);
let nextUserId = 100;

describe("GeneralChatPage", () => {
  beforeEach(() => {
    localStorage.clear();
    mocks.get.mockReset();
    mocks.post.mockReset();
    mocks.userId = nextUserId++;
    mocks.owner = new AbortController();
    mocks.signOutListener = null;
  });

  function emitSignOut(phase: "pending" | "final", userId = mocks.userId as number, generalChatRevoked = true) {
    const owner = mocks.owner as unknown as AuthOwner;
    const sessionEpoch = bindGeneralChatSession(owner, userId);
    rememberGeneralChatSignOut(owner, userId, sessionEpoch);
    mocks.signOutListener?.({
      type: "account-signout",
      phase,
      userId,
      sessionEpoch,
      eventId: `event-${phase}-${userId}-${sessionEpoch}`,
      ...(phase === "final" ? { generalChatRevoked } : {}),
    } as GeneralChatSignOutEvent);
  }

  it("requests an embedded grant only when chat is ready", async () => {
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    renderPage();
    expect(await screen.findByText("Embedded chat")).toBeTruthy();
    expect(mocks.post).toHaveBeenCalledWith("/general-chat/launch", undefined, expect.anything());
  });

  it("offers retry when the service is unavailable", async () => {
    mocks.get.mockResolvedValueOnce({ data: { enabled: true, embedded: true, ready: false } })
      .mockResolvedValueOnce({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getByText("Embedded chat")).toBeTruthy());
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });

  it("removes the chat immediately when the current auth owner is replaced", async () => {
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    renderPage();
    await screen.findByText("Embedded chat");
    act(() => mocks.owner.abort());
    await screen.findByRole("alert");
    expect(screen.queryByText("Embedded chat")).toBeNull();
  });

  it("clears only the matching account's chat after a sign-out in another tab", async () => {
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    renderPage();
    await screen.findByText("Embedded chat");

    act(() => emitSignOut("final", 2));
    expect(screen.getByText("Embedded chat")).toBeTruthy();

    act(() => emitSignOut("final", mocks.userId as number));
    await screen.findByText("General Chat was signed out. Sign in again to reopen it.");
    expect(screen.queryByText("Embedded chat")).toBeNull();
  });

  it("keeps a signed-out tab closed across navigation until a fresh sign-in", async () => {
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    const page = renderPage();
    await screen.findByText("Embedded chat");
    act(() => emitSignOut("final", mocks.userId as number));
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    page.unmount();
    const returned = renderPage();
    expect(await screen.findByText("General Chat was signed out. Sign in again to reopen it.")).toBeTruthy();
    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(mocks.post).toHaveBeenCalledTimes(1);
    returned.unmount();

    mocks.owner = new AbortController();
    activateGeneralChatSession(mocks.owner as unknown as AuthOwner, mocks.userId as number);
    renderPage();
    await screen.findByText("Embedded chat");
    expect(mocks.post).toHaveBeenCalledTimes(2);
  });

  it("receives the final result after navigating here during a pending sign-out", () => {
    beginGeneralChatSignOut(mocks.owner as unknown as AuthOwner, mocks.userId as number);
    renderPage();
    expect(screen.getByText("Signing out General Chat…")).toBeTruthy();
    act(() => emitSignOut("final", mocks.userId as number, false));
    expect(screen.getByRole("button", { name: "Retry sign-out" })).toBeTruthy();
    expect(mocks.get).not.toHaveBeenCalled();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("offers retry if the signing-out tab disappears and still accepts a late result", () => {
    vi.useFakeTimers();
    try {
      beginGeneralChatSignOut(mocks.owner as unknown as AuthOwner, mocks.userId as number);
      renderPage();
      expect(screen.getByText("Signing out General Chat…")).toBeTruthy();
      act(() => { vi.advanceTimersByTime(15_000); });
      expect(screen.getByRole("button", { name: "Retry sign-out" })).toBeTruthy();
      act(() => emitSignOut("final"));
      expect(screen.getByRole("button", { name: "Sign in again" })).toBeTruthy();
      expect(mocks.get).not.toHaveBeenCalled();
      expect(mocks.post).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not request a grant while identity is absent", async () => {
    mocks.userId = undefined;
    renderPage();
    await screen.findByText("General Chat was signed out. Sign in again to reopen it.");
    expect(mocks.get).not.toHaveBeenCalled();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("announces pending logout, then keeps retry available when revocation is unconfirmed", async () => {
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    renderPage();
    await screen.findByText("Embedded chat");

    act(() => emitSignOut("pending"));
    expect(screen.getByRole("status").textContent).toBe("Signing out General Chat…");
    expect(screen.queryByText("Embedded chat")).toBeNull();

    act(() => emitSignOut("final", mocks.userId as number, false));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("General Chat sign-out could not be confirmed. Existing sessions may still be active.");
    expect(screen.getByRole("button", { name: "Retry sign-out" })).toBeTruthy();
    expect(document.activeElement).toBe(alert);
  });

  it("does not restore a grant response that arrives after cross-tab sign-out", async () => {
    type GrantResponse = { data: { token: string; origin: string } };
    let resolveGrant!: (value: GrantResponse) => void;
    const grant = new Promise<GrantResponse>((resolve) => { resolveGrant = resolve; });
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockReturnValue(grant);
    renderPage();
    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));

    act(() => emitSignOut("final", mocks.userId as number));
    await screen.findByRole("alert");
    expect(mocks.post).toHaveBeenCalledWith("/general-chat/launch", undefined, {
      signal: expect.objectContaining({ aborted: true }),
    });
    // A transport may still deliver a response after abort. Flush React updates
    // before asserting that it cannot reopen the signed-out view.
    await act(async () => {
      resolveGrant({ data: { token: "late-grant", origin: "" } });
      await grant;
    });

    expect(screen.queryByText("Embedded chat")).toBeNull();
    expect(screen.getByText("General Chat was signed out. Sign in again to reopen it.")).toBeTruthy();
  });
});
