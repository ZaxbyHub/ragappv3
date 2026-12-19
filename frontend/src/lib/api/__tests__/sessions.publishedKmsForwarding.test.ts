// chatStream must forward the done frame's published_kms_in_context flag.
// parseSSEStream dispatches it (sessions.frameDispatch.test.ts), but chatStream
// hands the parser its ownership-guarded `ownedCallbacks`, so a callback missing
// from that map never reaches the caller (useSendMessage's
// onPublishedKmsInContext).
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../core", () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  API_BASE_URL: "/api",
  get _jwtAccessToken(): string | null {
    return null;
  },
  getCsrfCookie: () => null,
  getCsrfToken: () => null,
  ensureCsrfToken: vi.fn(async () => "test-token"),
  refreshAccessToken: vi.fn(async () => "refreshed-token"),
  isTokenNearExpiry: vi.fn(() => false),
}));

import { chatStream } from "../sessions";

const encoder = new TextEncoder();

function sseResponse(frames: string[]): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const frame of frames) controller.enqueue(encoder.encode(frame));
      controller.close();
    },
  });
  return {
    ok: true,
    status: 200,
    body: { getReader: () => stream.getReader() },
  } as unknown as Response;
}

describe("chatStream forwards published_kms_in_context", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([true, false])("delivers %s to the caller's onPublishedKmsInContext", async (included) => {
    fetchMock.mockResolvedValue(
      sseResponse([
        'data: {"type":"content","content":"answer"}\n\n',
        `data: ${JSON.stringify({ type: "done", published_kms_in_context: included })}\n\n`,
      ]),
    );
    const onPublishedKmsInContext = vi.fn();
    let completed = false;

    chatStream([{ role: "user", content: "q" }], {
      onMessage: vi.fn(),
      onError: vi.fn(),
      onComplete: () => {
        completed = true;
      },
      onPublishedKmsInContext,
    });

    await vi.waitFor(() => expect(completed).toBe(true));
    expect(onPublishedKmsInContext).toHaveBeenCalledOnce();
    expect(onPublishedKmsInContext).toHaveBeenCalledWith(included);
  });

  it("does not deliver the flag once the caller has cancelled mid-chunk", async () => {
    // Content and done arrive in ONE chunk, so the parser dispatches the done
    // frame after onMessage has cancelled: only the ownership guard stops it.
    fetchMock.mockResolvedValue(
      sseResponse([
        'data: {"type":"content","content":"answer"}\n\n' +
          `data: ${JSON.stringify({ type: "done", published_kms_in_context: true })}\n\n`,
      ]),
    );
    const onPublishedKmsInContext = vi.fn();
    let cancel: () => void = () => undefined;
    let delivered = false;
    // Precondition: the done frame must still be parsed after the cancel,
    // otherwise the not-called assertion below proves nothing about the guard
    // (e.g. if the parser stopped dispatching once aborted).
    const parseSpy = vi.spyOn(JSON, "parse");
    let parsesAtCancel = -1;

    try {
      cancel = chatStream([{ role: "user", content: "q" }], {
        onMessage: () => {
          delivered = true;
          cancel();
          parsesAtCancel = parseSpy.mock.calls.length;
        },
        onError: vi.fn(),
        onComplete: vi.fn(),
        onPublishedKmsInContext,
      });

      await vi.waitFor(() => expect(delivered).toBe(true));
      await new Promise((resolve) => setTimeout(resolve, 50));
      const doneParsedAfterCancel = parseSpy.mock.calls
        .slice(parsesAtCancel)
        .some(([text]) => typeof text === "string" && text.includes('"published_kms_in_context":true'));
      expect(doneParsedAfterCancel).toBe(true);
      expect(onPublishedKmsInContext).not.toHaveBeenCalled();
    } finally {
      parseSpy.mockRestore();
    }
  });
});
