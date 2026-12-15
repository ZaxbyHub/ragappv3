// Issue #1343: the done payload's clarification marker is parsed from the SSE
// stream (well-formed only) and survives a history reload through the
// canonical session-message mapper.
import { describe, expect, it } from "vitest";
import { parseSSEStream, type ChatClarification, type ChatSessionMessage, type ChatStreamCallbacks } from "./api";
import { mapSessionMessage } from "./chatMessageMapper";

const MARKER: ChatClarification = {
  candidates: ["Alex Rowan", "Alex Moreno"],
  pending_question: "When did he approve the expense?",
  pending_question_hash: "abc123",
};

function makeReader(events: object[]): ReadableStreamDefaultReader<Uint8Array> {
  const encoder = new TextEncoder();
  const body = events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join("");
  return new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(body));
      controller.close();
    },
  }).getReader();
}

async function clarificationsFrom(done: object): Promise<ChatClarification[]> {
  const calls: ChatClarification[] = [];
  const callbacks: ChatStreamCallbacks = {
    onMessage: () => {},
    onClarification: (c) => calls.push(c),
    onComplete: () => {},
  };
  await parseSSEStream(makeReader([{ type: "done", sources: [], ...done }]), callbacks);
  return calls;
}

describe("clarification marker (issue #1343)", () => {
  it("forwards a well-formed clarification from the done event", async () => {
    expect(await clarificationsFrom({ clarification: MARKER })).toEqual([MARKER]);
  });

  it("fires nothing for a null or absent clarification", async () => {
    expect(await clarificationsFrom({ clarification: null })).toEqual([]);
    expect(await clarificationsFrom({})).toEqual([]);
  });

  it("drops a malformed clarification", async () => {
    expect(
      await clarificationsFrom({ clarification: { candidates: "Alex", pending_question: "q" } })
    ).toEqual([]);
    expect(
      await clarificationsFrom({
        clarification: { ...MARKER, candidates: ["Alex", 7] },
      })
    ).toEqual([]);
  });

  it("maps a stored marker onto the message on history reload", () => {
    const row: ChatSessionMessage = {
      id: 9,
      role: "assistant",
      content: "Which Alex do you mean?",
      sources: null,
      created_at: "2026-12-14T00:00:00Z",
      clarification: MARKER,
    };
    expect(mapSessionMessage(row).clarification).toEqual(MARKER);
    expect(mapSessionMessage({ ...row, clarification: null }).clarification).toBeUndefined();
  });

  it("drops a stored marker of the wrong shape on history reload", () => {
    const row: ChatSessionMessage = {
      id: 9,
      role: "assistant",
      content: "Which Alex do you mean?",
      sources: null,
      created_at: "2026-12-14T00:00:00Z",
    };
    for (const stored of [
      { candidates: "Alex", pending_question: "q", pending_question_hash: "h" },
      { ...MARKER, candidates: ["Alex", 7] },
      { candidates: ["Alex"], pending_question: "q" },
      "not a marker",
    ]) {
      const message = mapSessionMessage({
        ...row,
        clarification: stored as unknown as ChatClarification,
      });
      expect(message.clarification).toBeUndefined();
    }
  });
});
