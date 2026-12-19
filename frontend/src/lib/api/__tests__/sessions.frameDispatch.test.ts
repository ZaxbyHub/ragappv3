// Issue #1254 (A4-03, Design 4): parseSSEStream dispatches one SSE event per
// WHATWG framing — `data:` and `id:` lines are pending until the frame's
// blank line, and the id is committed BEFORE the frame's payload is handled.
// The backend writes `data:` before `id:` (fastapi.sse.format_sse_event:
// b'data: {...}\nid: 7\n\n'), so the pre-#1254 line-at-a-time parser handed a
// frame's content to the caller while lastEventId still held the PREVIOUS id;
// a connection cut between the two lines then replayed already-rendered
// content on resume. Frames below are fed in that backend order.
import { describe, expect, it, vi } from "vitest";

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

import { parseSSEStream, SSEResumeState } from "../sessions";

const encoder = new TextEncoder();

/** A reader that yields `chunks` in order, then either closes cleanly or fails. */
function scriptedReader(
  chunks: string[],
  end: "close" | Error,
): ReadableStreamDefaultReader<Uint8Array> {
  let index = 0;
  return {
    read: async () => {
      if (index < chunks.length) {
        return { done: false, value: encoder.encode(chunks[index++]) };
      }
      if (end === "close") return { done: true, value: undefined };
      throw end;
    },
    cancel: async () => undefined,
    releaseLock: () => undefined,
    closed: Promise.resolve(undefined),
  } as unknown as ReadableStreamDefaultReader<Uint8Array>;
}

describe("parseSSEStream frame-atomic dispatch (issue #1254)", () => {
  it("a frame cut between its data and id lines is not dispatched", async () => {
    const state: SSEResumeState = { lastEventId: null };
    const onMessage = vi.fn();
    const reader = scriptedReader(
      [
        // A complete backend-order frame.
        "data: {\"type\":\"content\",\"content\":\"a\"}\nid: 7\n\n",
        // The next frame, cut after its data line (its id line never arrives).
        "data: {\"type\":\"content\",\"content\":\"b\"}\n",
      ],
      // A dropped connection, not a clean close.
      new TypeError("network error"),
    );

    await expect(parseSSEStream(reader, { onMessage }, state)).rejects.toThrow(
      "network error",
    );

    expect(onMessage.mock.calls).toEqual([["a"]]);
    expect(state.lastEventId).toBe("7");
  });

  it("lastEventId equals the frame id when its content is delivered", async () => {
    const state: SSEResumeState = { lastEventId: "8" };
    const seen: Array<{ content: string; lastEventId: string | null }> = [];
    const reader = scriptedReader(
      [
        "data: {\"type\":\"content\",\"content\":\"x\"}\nid: 9\n\n",
        "data: {\"type\":\"done\"}\nid: 10\n\n",
      ],
      "close",
    );

    await parseSSEStream(
      reader,
      {
        onMessage: (content: string) => {
          seen.push({ content, lastEventId: state.lastEventId });
        },
        onComplete: () => undefined,
      },
      state,
    );

    expect(seen).toEqual([{ content: "x", lastEventId: "9" }]);
    expect(state.lastEventId).toBe("10");
  });

  it("a final frame without its blank line still dispatches on a clean close", async () => {
    const state: SSEResumeState = { lastEventId: null };
    const onMessage = vi.fn();
    const onError = vi.fn();
    const reader = scriptedReader(
      ["data: {\"type\":\"content\",\"content\":\"tail\"}\nid: 3\n"],
      "close",
    );

    await parseSSEStream(reader, { onMessage, onError }, state);

    expect(onMessage.mock.calls).toEqual([["tail"]]);
    expect(state.lastEventId).toBe("3");
    // No completion marker arrived: still the CHAT-004 interrupted path.
    expect(onError).toHaveBeenCalledTimes(1);
    expect(onError.mock.calls[0][0].name).toBe("ChatInterruptedError");
  });

  it("dispatches the published KMS context flag from done frames", async () => {
    for (const included of [true, false]) {
      const onPublishedKmsInContext = vi.fn();
      const callbacks = {
        onMessage: vi.fn(),
        onError: vi.fn(),
        onComplete: vi.fn(),
        onPublishedKmsInContext,
      };
      const reader = scriptedReader(
        [
          `data: ${JSON.stringify({ type: "done", published_kms_in_context: included })}\n\n`,
        ],
        "close",
      );

      await parseSSEStream(reader, callbacks, { lastEventId: null });

      expect(onPublishedKmsInContext).toHaveBeenCalledOnce();
      expect(onPublishedKmsInContext).toHaveBeenCalledWith(included);
    }
  });
});
