import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { GeneralChatLaunch } from "./GeneralChatLaunch";
import { apiClient } from "@/lib/api/core";

const authMocks = vi.hoisted(() => ({
  owner: new AbortController(),
  ownerListeners: new Set<() => void>(),
  userId: 7,
  signedOut: false,
  signOutListener: null as ((event: { userId: number; phase: string }) => void) | null,
}));

vi.mock("@/lib/api/core", () => ({
  apiClient: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("@/lib/api/auth-lifecycle", () => ({
  captureAuthOwner: () => authMocks.owner,
  isCurrentAuthOwner: (owner: unknown) => owner === authMocks.owner && !authMocks.owner.signal.aborted,
  onAuthOwnerReplacement: (listener: () => void) => {
    authMocks.ownerListeners.add(listener);
    return () => authMocks.ownerListeners.delete(listener);
  },
}));
vi.mock("@/lib/general-chat-signout", () => ({
  isGeneralChatSignedOut: () => authMocks.signedOut,
  subscribeGeneralChatSignOut: (listener: (event: { userId: number; phase: string }) => void) => {
    authMocks.signOutListener = listener;
    return () => {
      if (authMocks.signOutListener === listener) authMocks.signOutListener = null;
    };
  },
}));
vi.mock("@/stores/useAuthStore", () => ({
  useAuthStore: Object.assign(
    (selector: (state: { user: { id: number } }) => unknown) => selector({ user: { id: authMocks.userId } }),
    { getState: () => ({ user: { id: authMocks.userId } }) },
  ),
}));

afterEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
  authMocks.owner = new AbortController();
  authMocks.ownerListeners.clear();
  authMocks.userId = 7;
  authMocks.signedOut = false;
  authMocks.signOutListener = null;
});

describe("General Chat handoff", () => {
  it("only passes the grant in a fragment and suppresses the knowledge chat referrer", async () => {
    vi.mocked(apiClient.get).mockResolvedValue({ data: { enabled: true } });
    vi.mocked(apiClient.post).mockResolvedValue({
      data: { origin: "https://chat.example.org", token: "opaque" },
    });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    render(<GeneralChatLaunch />);
    fireEvent.click(await screen.findByRole("button", { name: "General Chat" }));
    await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
    expect(apiClient.post).toHaveBeenCalledWith("/general-chat/launch", undefined, {
      signal: expect.any(AbortSignal),
    });
    expect(click.mock.contexts[0]).toMatchObject({
      href: "https://chat.example.org/#token=opaque",
      referrerPolicy: "no-referrer",
    });
  });

  it("refreshes discovery when a new session replaces the owner for the same account", async () => {
    vi.mocked(apiClient.get).mockResolvedValue({ data: { enabled: true } });
    let finish!: (value: { data: { origin: string; token: string } }) => void;
    vi.mocked(apiClient.post).mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const view = render(<GeneralChatLaunch />);
    fireEvent.click(await screen.findByRole("button", { name: "General Chat" }));
    const oldOwner = authMocks.owner;
    const launchSignal = vi.mocked(apiClient.post).mock.calls[0]?.[2]?.signal;
    expect(launchSignal).toBeInstanceOf(AbortSignal);
    expect(launchSignal?.aborted).toBe(false);
    act(() => {
      authMocks.owner = new AbortController();
      oldOwner.abort();
      expect(launchSignal?.aborted).toBe(true);
      for (const listener of [...authMocks.ownerListeners]) listener();
    });
    await waitFor(() => expect(apiClient.get).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("button", { name: "General Chat" })).toBeEnabled();
    await act(async () => finish({ data: { origin: "https://chat.example.org", token: "obsolete" } }));
    expect(click).not.toHaveBeenCalled();
    vi.mocked(apiClient.post).mockResolvedValueOnce({ data: { origin: "https://chat.example.org", token: "fresh" } });
    fireEvent.click(screen.getByRole("button", { name: "General Chat" }));
    await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
    expect(click.mock.contexts[0]).toMatchObject({ href: "https://chat.example.org/#token=fresh" });
    view.unmount();
    expect(authMocks.ownerListeners.size).toBe(0);
  });

  it("refuses to pass a grant over insecure transport", async () => {
    vi.mocked(apiClient.get).mockResolvedValue({ data: { enabled: true } });
    vi.mocked(apiClient.post).mockResolvedValue({
      data: { origin: "http://chat.example.org", token: "opaque" },
    });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    render(<GeneralChatLaunch />);
    fireEvent.click(await screen.findByRole("button", { name: "General Chat" }));
    expect(await screen.findByRole("button", { name: "Retry General Chat" })).toBeTruthy();
    expect(click).not.toHaveBeenCalled();
  });

  it("aborts a split-origin grant request when peer sign-out starts", async () => {
    let resolveLaunch!: (value: { data: { origin: string; token: string } }) => void;
    vi.mocked(apiClient.get).mockResolvedValue({ data: { enabled: true } });
    vi.mocked(apiClient.post).mockReturnValue(new Promise((resolve) => { resolveLaunch = resolve; }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    render(<GeneralChatLaunch />);
    fireEvent.click(await screen.findByRole("button", { name: "General Chat" }));
    await waitFor(() => expect(apiClient.post).toHaveBeenCalledTimes(1));

    const requestConfig = vi.mocked(apiClient.post).mock.calls[0]?.[2] as { signal?: AbortSignal } | undefined;
    expect(requestConfig?.signal?.aborted).toBe(false);
    act(() => {
      authMocks.signedOut = true;
      authMocks.signOutListener?.({ userId: 7, phase: "pending" });
    });
    expect(requestConfig?.signal?.aborted).toBe(true);
    act(() => resolveLaunch({ data: { origin: "https://chat.example.org", token: "late-grant" } }));
    await Promise.resolve();

    expect(click).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "General Chat" })).toBeNull();
  });
});
