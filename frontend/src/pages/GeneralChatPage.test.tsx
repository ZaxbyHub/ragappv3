import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import GeneralChatPage from "./GeneralChatPage";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), userId: 1, owner: new AbortController() }));
vi.mock("@/lib/api/core", () => ({ apiClient: { get: mocks.get, post: mocks.post } }));
vi.mock("@/lib/api/auth-lifecycle", () => ({ captureAuthOwner: () => mocks.owner, isCurrentAuthOwner: () => !mocks.owner.signal.aborted }));
vi.mock("@/stores/useAuthStore", () => ({ useAuthStore: (selector: (state: unknown) => unknown) => selector({ user: { id: mocks.userId } }) }));
vi.mock("@/general/GeneralChat", () => ({ GeneralChat: () => <div>Embedded chat</div> }));

describe("GeneralChatPage", () => {
  beforeEach(() => { mocks.get.mockReset(); mocks.post.mockReset(); mocks.userId = 1; mocks.owner = new AbortController(); });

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
});
