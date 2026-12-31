import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import GeneralChatPage from "./GeneralChatPage";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  userId: 1 as number | undefined,
  owner: new AbortController(),
  signOutListener: null as ((userId: number) => void) | null,
}));
vi.mock("@/lib/api/core", () => ({ apiClient: { get: mocks.get, post: mocks.post } }));
vi.mock("@/lib/api/auth-lifecycle", () => ({ captureAuthOwner: () => mocks.owner, isCurrentAuthOwner: () => !mocks.owner.signal.aborted }));
vi.mock("@/lib/general-chat-signout", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/general-chat-signout")>(),
  subscribeGeneralChatSignOut: (listener: (userId: number) => void) => {
    mocks.signOutListener = listener;
    return () => {
      if (mocks.signOutListener === listener) mocks.signOutListener = null;
    };
  },
}));
vi.mock("@/stores/useAuthStore", () => ({ useAuthStore: (selector: (state: unknown) => unknown) => selector({ user: { id: mocks.userId } }) }));
vi.mock("@/general/GeneralChat", () => ({ GeneralChat: () => <div>Embedded chat</div> }));

describe("GeneralChatPage", () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.post.mockReset();
    mocks.userId = 1;
    mocks.owner = new AbortController();
    mocks.signOutListener = null;
  });

  it("requests an embedded grant only when chat is ready", async () => {
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    render(<GeneralChatPage />);
    expect(await screen.findByText("Embedded chat")).toBeTruthy();
    expect(mocks.post).toHaveBeenCalledWith("/general-chat/launch", undefined, expect.anything());
  });

  it("offers retry when the service is unavailable", async () => {
    mocks.get.mockResolvedValueOnce({ data: { enabled: true, embedded: true, ready: false } })
      .mockResolvedValueOnce({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    render(<GeneralChatPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getByText("Embedded chat")).toBeTruthy());
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });

  it("removes the chat immediately when the current auth owner is replaced", async () => {
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    render(<GeneralChatPage />);
    await screen.findByText("Embedded chat");
    act(() => mocks.owner.abort());
    await screen.findByRole("alert");
    expect(screen.queryByText("Embedded chat")).toBeNull();
  });

  it("clears only the matching account's chat after a sign-out in another tab", async () => {
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    render(<GeneralChatPage />);
    await screen.findByText("Embedded chat");

    act(() => mocks.signOutListener?.(2));
    expect(screen.getByText("Embedded chat")).toBeTruthy();

    act(() => mocks.signOutListener?.(1));
    await screen.findByRole("alert");
    expect(screen.queryByText("Embedded chat")).toBeNull();
  });

  it("keeps a signed-out tab closed across navigation until a fresh sign-in", async () => {
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockResolvedValue({ data: { token: "grant", origin: "" } });
    const page = render(<GeneralChatPage />);
    await screen.findByText("Embedded chat");
    act(() => mocks.signOutListener?.(1));
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    page.unmount();
    const returned = render(<GeneralChatPage />);
    expect(await screen.findByText("Sign in again to open General Chat.")).toBeTruthy();
    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(mocks.post).toHaveBeenCalledTimes(1);
    returned.unmount();

    mocks.owner = new AbortController();
    render(<GeneralChatPage />);
    await screen.findByText("Embedded chat");
    expect(mocks.post).toHaveBeenCalledTimes(2);
  });

  it("does not request a grant while identity is absent", async () => {
    mocks.userId = undefined;
    render(<GeneralChatPage />);
    await screen.findByText("Sign in again to open General Chat.");
    expect(mocks.get).not.toHaveBeenCalled();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("does not restore a grant response that arrives after cross-tab sign-out", async () => {
    let resolveGrant!: (value: { data: { token: string; origin: string } }) => void;
    mocks.get.mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockReturnValue(new Promise((resolve) => { resolveGrant = resolve; }));
    render(<GeneralChatPage />);
    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));

    act(() => mocks.signOutListener?.(1));
    await screen.findByRole("alert");
    act(() => resolveGrant({ data: { token: "late-grant", origin: "" } }));
    await Promise.resolve();

    expect(screen.queryByText("Embedded chat")).toBeNull();
    expect(screen.getByText("Sign in again to open General Chat.")).toBeTruthy();
  });
});
