import type { ChatSessionMessage, UsedMemory } from "@/lib/api";
import type { Message } from "@/stores/useChatStore";
import { isChatClarification } from "@/lib/clarification";

/** Shown in place of a personal memory the viewer did not author (PR #1300). */
export const REDACTED_MEMORY_TEXT = "Personal memory (hidden)";

/** A memory's display text: the placeholder for a server-redacted entry. */
export function memoryDisplayContent(memory: UsedMemory): string {
  return memory.redacted ? REDACTED_MEMORY_TEXT : memory.content;
}

/**
 * THE canonical API-to-store message mapper (issue #507).
 *
 * Every load path — ordinary session load (ChatShell) and fork (TranscriptPane)
 * — must use this single mapper so no field is silently dropped (UI-039: the
 * fork path used to lose kms_refs and mode) and the DEEP-D-01 assessment
 * fields round-trip through save → load → fork.
 *
 * This is also the single place where the backend's nullable ``status`` is
 * normalized: legacy rows (status NULL) render as "complete" — we never invent
 * evidence, we just apply the documented default.
 */
export function mapSessionMessage(m: ChatSessionMessage): Message {
  return {
    id: m.id.toString(),
    role: m.role as "user" | "assistant",
    content: m.content,
    sources: m.sources ?? undefined,
    memoriesUsed: m.memories ?? undefined,
    wikiRefs: m.wiki_refs ?? undefined,
    kmsRefs: m.kms_refs ?? undefined,
    publishedKmsInContext: m.published_kms_in_context ?? undefined,
    mode: m.mode ?? undefined,
    citationConfidence: m.citation_confidence ?? undefined,
    unverifiableClaims: m.unverifiable_claims ?? undefined,
    currencyWarnings: m.currency_warnings ?? undefined,
    citationEnforcement: m.citation_enforcement ?? undefined,
    // Issue #1343: a stored marker of the wrong shape is dropped, as on SSE.
    clarification: isChatClarification(m.clarification) ? m.clarification : undefined,
    turnId: m.turn_id ?? undefined,
    status: m.status ?? "complete",
    seq: m.seq ?? null,
    created_at: m.created_at,
    feedback: m.feedback ?? null,
  };
}
