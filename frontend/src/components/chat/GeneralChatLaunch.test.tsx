import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { GeneralChatLaunch } from "./GeneralChatLaunch";
import { apiClient } from "@/lib/api/core";

vi.mock("@/lib/api/core", () => ({
  apiClient: { get: vi.fn(), post: vi.fn() },
}));

afterEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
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
    expect(apiClient.post).toHaveBeenCalledWith("/general-chat/launch");
    expect(click.mock.contexts[0]).toMatchObject({
      href: "https://chat.example.org/#token=opaque",
      referrerPolicy: "no-referrer",
    });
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
});
