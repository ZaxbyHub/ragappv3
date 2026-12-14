import { describe, expect, it } from "vitest";
import { apiClient } from "./core";

function responseErrorHandler(): (error: unknown) => Promise<unknown> {
  const handlers = (apiClient.interceptors as unknown as { response: { handlers: Array<{ rejected: (error: unknown) => Promise<unknown> }> } }).response.handlers;
  return handlers[handlers.length - 1].rejected;
}

describe("structured API error details", () => {
  it("uses the safe detail message for a duplicate promotion and does not stringify opaque fields", async () => {
    const error = {
      config: { url: "/wiki/memories/promote", method: "post", headers: {} },
      response: { status: 409, statusText: "Conflict", data: { detail: { message: "Memory has already been promoted", page_id: 27 } }, headers: {} },
      isAxiosError: true, message: "Request failed with status code 409", name: "AxiosError",
    };
    const normalized = await responseErrorHandler()(error).then(() => null, (caught: unknown) => caught);
    expect(normalized).toBeInstanceOf(Error);
    expect((normalized as Error & { status?: number }).message).toBe("Memory has already been promoted");
    expect((normalized as Error & { status?: number }).status).toBe(409);
    expect((normalized as Error).message).not.toContain("27");
    expect((normalized as Error).message).not.toContain("[object Object]");
  });
});
