import type { ChatClarification } from "@/lib/api/core";
import type { Message } from "@/stores/useChatStore";

/**
 * Issue #1343: a clarification marker is used only when it has the
 * documented shape (the SSE done frame and a history reload alike); anything
 * else is dropped.
 */
export function isChatClarification(value: unknown): value is ChatClarification {
  if (value === null || typeof value !== "object") return false;
  const c = value as Partial<ChatClarification>;
  return (
    Array.isArray(c.candidates) &&
    c.candidates.every((name) => typeof name === "string") &&
    typeof c.pending_question === "string" &&
    typeof c.pending_question_hash === "string"
  );
}

/**
 * The marker field a re-saved row carries: an assistant row keeps its
 * pending clarification, so a restored clarification turn still resumes
 * after a reload.
 */
export function restoredClarification(m: Message): { clarification?: ChatClarification } {
  return m.role === "assistant" && m.clarification ? { clarification: m.clarification } : {};
}
