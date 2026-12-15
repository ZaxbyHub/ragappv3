import { apiClient, API_BASE_URL, _jwtAccessToken, getCsrfCookie, getCsrfToken, ChatStreamCallbacks, ChatMessage, Source, UsedMemory, WikiReference, KMSReference, CitationValidationDebug, ChatMetadataFilter, CitationEnforcement, ChatClarification, ChatSession, ChatSessionDetail, ChatSessionMessage, CreateSessionRequest, AddMessageRequest, ChatHistoryItem, ensureCsrfToken, refreshAccessToken, isTokenNearExpiry, httpStatusOf } from "./core";
import { setChatHistory as storageSetChatHistory, getChatHistory as storageGetChatHistory } from "../storage";
import { captureAuthOwner, captureAuthPrincipalGeneration, isCurrentAuthOwner, subscribeAuthPrincipal } from "./auth-lifecycle";

// ============================================================================
// SSE Streaming
// ============================================================================

// Issue #1343: the done payload's clarification marker is forwarded only
// when it has the documented shape; anything else is dropped.
function isChatClarification(value: unknown): value is ChatClarification {
  if (value === null || typeof value !== "object") return false;
  const c = value as Partial<ChatClarification>;
  return (
    Array.isArray(c.candidates) &&
    c.candidates.every((name) => typeof name === "string") &&
    typeof c.pending_question === "string" &&
    typeof c.pending_question_hash === "string"
  );
}

// Resume-state holder for fetch-based SSE reconnection (issue #555). A
// fetch-based client gets none of EventSource's automatic last-event-id
// tracking, so the id from each frame's `id:` field is recorded here and the
// caller (chatStream) resends it as the `Last-Event-ID` header when it
// reconnects.
export interface SSEResumeState {
  lastEventId: string | null;
}

// Ten backend heartbeats (CHAT_HEARTBEAT_INTERVAL = 15 s, chat.py): a healthy
// stream always yields at least a comment within this window, so it can never
// false-positive on a legitimate long-running generation (#774).
const CHAT_STREAM_INACTIVITY_TIMEOUT_MS = 150_000;

export async function parseSSEStream(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  callbacks: ChatStreamCallbacks,
  resumeState?: SSEResumeState,
  signal?: AbortSignal,
): Promise<void> {
  const decoder = new TextDecoder();
  let buffer = "";
  let completed = false;
  // Issue #1254: one pending SSE event (WHATWG framing), dispatched on its
  // terminating blank line.
  let pendingData: string[] = [];
  let pendingId: string | null = null;
  let hasPendingId = false;

  const completeOnce = () => {
    if (completed) return;
    completed = true;
    callbacks.onComplete?.();
  };

  // Field/event names we explicitly drop on receipt. Lowercase comparison.
  const REASONING_TYPES = new Set([
    "reasoning",
    "reasoning_content",
    "thinking",
    "thinking_content",
  ]);

  while (true) {
    // Inactivity guard (#774 / TQ-sweep-B05-03): the backend emits an SSE
    // heartbeat comment every CHAT_HEARTBEAT_INTERVAL (15 s) even during long
    // generation gaps, so a stream that yields no bytes for ten intervals is
    // dead, not slow. The race (not reader.read() itself) is what lets this
    // loop notice and tear the connection down. Same shape as
    // useDraftRoomEvents' readWithInactivityTimeout; kept local because lib
    // must not import from hooks.
    let readResult: ReadableStreamReadResult<Uint8Array>;
    try {
      readResult = await new Promise<ReadableStreamReadResult<Uint8Array>>((resolve, reject) => {
        const inactivity = new Error("chat_stream_inactivity");
        inactivity.name = "ChatStreamInactivityError";
        let settled = false;
        const detach = () => {
          clearTimeout(timer);
          signal?.removeEventListener("abort", onAbort);
        };
        const finish = (result?: ReadableStreamReadResult<Uint8Array>, error?: unknown, failed = false) => {
          if (settled) return;
          settled = true;
          detach();
          if (failed) reject(error);
          else resolve(result!);
        };
        const onAbort = () => finish(undefined, new DOMException("Stream retired", "AbortError"), true);
        const timer = setTimeout(() => finish(undefined, inactivity, true), CHAT_STREAM_INACTIVITY_TIMEOUT_MS);
        signal?.addEventListener("abort", onAbort);
        if (signal?.aborted) { onAbort(); return; }
        reader.read().then((result) => finish(result), (error) => finish(undefined, error, true));
      });
    } catch (err) {
      if (!(err instanceof Error) || err.name !== "ChatStreamInactivityError") {
        // A genuine read failure keeps its original propagation (the outer
        // catch forwards it); only the deadline takes the stalled path.
        throw err;
      }
      // Stalled stream: tear down the reader so a hung-but-open connection is
      // actually cancelled rather than abandoned, then take the same path as
      // an EOF without the completion marker (CHAT-004): interrupted,
      // retryable via the resume machinery. Never fire onComplete here — a
      // stall is not a completion.
      void Promise.resolve(reader.cancel()).catch(() => {});
      if (!completed) {
        completed = true;
        const stalled = new Error(
          "The response stream stalled before the answer finished."
        );
        stalled.name = "ChatInterruptedError";
        callbacks.onError?.(stalled);
      }
      break;
    }
    const { done, value } = readResult;
    let lines: string[];
    if (done) {
      // Issue #1254 (Design 4): a clean close dispatches a pending event that
      // has data (a final frame without its terminating blank line); the
      // abort, error and stall paths above never reach here, so a frame cut
      // by a dropped connection is never dispatched.
      lines = pendingData.length > 0 ? [""] : [];
    } else {
      buffer += decoder.decode(value, { stream: true });
      lines = buffer.split("\n");
      buffer = lines.pop() || "";
    }

    for (const line of lines) {
      const trimmed = line.trim();
      // Heartbeat comments (`:` prefix) carry no id and are ignored.
      if (trimmed.startsWith(":")) continue;
      // Issue #555: track the SSE event id (WHATWG: `id:` field, optional
      // space; an empty value resets the last event id). Issue #1254: the id
      // is only PENDING until the frame's blank line, because the backend
      // (fastapi.sse.format_sse_event) writes `data:` BEFORE `id:`.
      if (trimmed.startsWith("id:")) {
        pendingId = trimmed.slice(3).trim() || null;
        hasPendingId = true;
        continue;
      }
      if (trimmed.startsWith("data: ")) {
        pendingData.push(trimmed.slice(6));
        continue;
      }
      if (trimmed !== "") continue;
      // Blank line: dispatch the frame. Commit its id FIRST so the resume
      // position never lags content the caller has already rendered.
      if (resumeState && hasPendingId) {
        resumeState.lastEventId = pendingId;
      }
      const payloads = pendingData;
      pendingData = [];
      pendingId = null;
      hasPendingId = false;
      // Each `data:` line keeps its own per-payload handling (the backend's
      // frames carry exactly one single-line JSON `data:` line each).
      for (const data of payloads) {
          if (data === "[DONE]") {
            completeOnce();
            return;
          }
          try {
            const parsed = JSON.parse(data);
            if (parsed.type === 'error') {
              completed = true; // onError is terminal; never fire it twice
              // Issue #684: carry the server's rejection code (e.g.
              // ADMISSION_REJECTED vs ADMISSION_REJECTED_PREWRITTEN) so
              // terminal handlers can distinguish "nothing was written for
              // this turn" from "the durable user row already exists".
              const streamError = new Error(parsed.message || 'Chat stream error');
              if (typeof parsed.code === 'string' && parsed.code) {
                (streamError as Error & { code?: string }).code = parsed.code;
              }
              callbacks.onError?.(streamError);
              return;
            }
            if (parsed.type === 'mode' && (parsed.mode === 'instant' || parsed.mode === 'thinking')) {
              callbacks.onMode?.(parsed.mode);
              continue;
            }
            if (parsed.type === 'stage' && typeof parsed.stage === 'string') {
              callbacks.onStage?.(parsed.stage);
              continue;
            }
            // Versioned candidate evidence (issue #508): only version 1 is
            // understood. Unknown versions, an absent version, or malformed
            // candidates are ignored silently — old backends never emit this
            // event and newer-shape mismatches must degrade without crashing.
            if (parsed.type === 'evidence') {
              if (parsed.version === 1 && Array.isArray(parsed.candidates)) {
                callbacks.onEvidenceCandidates?.(parsed.candidates as Source[]);
              }
              continue;
            }
            // Provider reasoning on its own additive event type (issue #554).
            // Deliberately threaded here rather than falling through: the
            // REASONING_TYPES drop-set below keeps guarding the legacy
            // reasoning/reasoning_content/thinking/thinking_content names,
            // and this handler only accepts well-formed string text.
            if (parsed.type === 'reasoning_delta') {
              if (typeof parsed.text === 'string') {
                callbacks.onReasoning?.(parsed.text);
              }
              continue;
            }
            // Defense in depth: drop any reasoning/thinking event regardless of
            // whether it appears as ``type`` or as a content field.
            const eventType = typeof parsed.type === "string" ? parsed.type.toLowerCase() : "";
            if (REASONING_TYPES.has(eventType)) {
              continue;
            }
            // Only forward content from explicit "content" events to avoid
            // accidentally streaming a reasoning blob that happened to contain
            // a ``content`` field.
            if (parsed.content && (eventType === "content" || eventType === "" || eventType === "fallback")) {
              // Strip any reasoning-named keys before forwarding (paranoid).
              callbacks.onMessage(parsed.content);
            }
            if (Array.isArray(parsed.sources) && parsed.sources.length > 0) {
              const scoreType = ((parsed as { score_type?: Source["score_type"] }).score_type
                ?? "distance") as Source["score_type"];
              // Issue #1070: a source may carry its OWN score_type (currently
              // only "fts", the per-source kind for a real BM25 `_score`) that
              // diverges from the payload's global typing. The source's own
              // kind wins; sources without one keep the global default so the
              // historical behavior is unchanged for dense/rerank rows.
              const enrichedSources = parsed.sources.map((s: Source) => ({
                ...s,
                score_type: s.score_type ?? scoreType,
              }));
              callbacks.onSources?.(enrichedSources);
            }
            if (Array.isArray(parsed.memories_used) && parsed.memories_used.length > 0) {
              // Backend may emit either bare strings (legacy) or structured
              // UsedMemory dicts. Normalize to structured shape; if a string is
              // received, synthesize a minimal record so the UI still renders.
              const normalized: UsedMemory[] = parsed.memories_used.map(
                (m: unknown, idx: number): UsedMemory => {
                  if (typeof m === "string") {
                    return {
                      id: `M${idx + 1}`,
                      memory_label: `M${idx + 1}`,
                      content: m,
                    };
                  }
                  const obj = m as Partial<UsedMemory> & { id?: unknown };
                  const fallbackLabel = `M${idx + 1}`;
                  return {
                    id: String(obj.id ?? fallbackLabel),
                    memory_label: obj.memory_label ?? fallbackLabel,
                    content: typeof obj.content === "string" ? obj.content : "",
                    category: obj.category ?? null,
                    tags: obj.tags ?? null,
                    source: obj.source ?? null,
                    vault_id: obj.vault_id ?? null,
                    score: obj.score ?? null,
                    score_type: obj.score_type ?? null,
                    created_at: obj.created_at ?? null,
                    updated_at: obj.updated_at ?? null,
                  };
                }
              );
              callbacks.onMemories?.(normalized);
            }
            if (Array.isArray(parsed.wiki_used) && parsed.wiki_used.length > 0) {
              callbacks.onWiki?.(parsed.wiki_used as WikiReference[]);
            }
            if (Array.isArray(parsed.kms_used) && parsed.kms_used.length > 0) {
              callbacks.onKMS?.(parsed.kms_used as KMSReference[]);
            }
            if (parsed.published_kms_in_context === true || parsed.published_kms_in_context === false) {
              callbacks.onPublishedKmsInContext?.(parsed.published_kms_in_context);
            }
            if (parsed.citation_validation && typeof parsed.citation_validation === "object") {
              callbacks.onCitationValidation?.(parsed.citation_validation as CitationValidationDebug);
            }
            if (typeof parsed.repaired_content === "string") {
              // Reconcile the message to the citation-clean content before
              // onComplete persists it (fired only when citations were stripped).
              callbacks.onFinalContent?.(parsed.repaired_content);
            }
            // FR-004: extract citation confidence and unverifiable claims from done payload.
            if (typeof parsed.citation_confidence === "object" && parsed.citation_confidence !== null) {
              callbacks.onCitationConfidence?.(parsed.citation_confidence as Record<string, number>);
            }
            if (Array.isArray(parsed.unverifiable_claims)) {
              callbacks.onUnverifiableClaims?.(parsed.unverifiable_claims as string[]);
            }
            // Issue #510 (AC-17 / UI-004): currency warnings and the citation
            // enforcement outcome ride on the done payload; both are optional.
            if (Array.isArray(parsed.currency_warnings)) {
              callbacks.onCurrencyWarnings?.(parsed.currency_warnings as string[]);
            }
            if (parsed.citation_enforcement && typeof parsed.citation_enforcement === "object") {
              callbacks.onCitationEnforcement?.(parsed.citation_enforcement as CitationEnforcement);
            }
            // Issue #1343: a pending clarification marker (null when none).
            if (isChatClarification(parsed.clarification)) {
              callbacks.onClarification?.(parsed.clarification);
            }
            if (eventType === "done") {
              // Issue #554: reasoning accounting rides the done event inside
              // llm_metrics (optional — older backends omit the keys).
              const metrics = (
                parsed as {
                  llm_metrics?: {
                    reasoning_duration_ms?: unknown;
                    reasoning_tokens_estimate?: unknown;
                    finish_reason?: unknown;
                  };
                }
              ).llm_metrics;
              // Issue #573 (AC2): surface why generation stopped — "length"
              // marks a max_tokens truncation and drives the Continue action.
              // Fired before onComplete so the message is stamped before the
              // turn-final persistence reads it.
              if (
                metrics &&
                typeof metrics.finish_reason === "string" &&
                metrics.finish_reason.length > 0
              ) {
                callbacks.onFinishReason?.(metrics.finish_reason);
              }
              if (metrics && typeof metrics === "object") {
                const durationMs = metrics.reasoning_duration_ms;
                const tokensEstimate = metrics.reasoning_tokens_estimate;
                callbacks.onReasoningMetrics?.({
                  durationMs: typeof durationMs === "number" ? durationMs : undefined,
                  tokensEstimate:
                    typeof tokensEstimate === "number" ? tokensEstimate : undefined,
                });
              }
              completeOnce();
              return;
            }
          } catch {
            // JSON.parse failed — the server sent a malformed SSE chunk.
            // Do NOT forward raw data to onMessage: it could contain thinking
            // content (reasoning_content, <think>, _lhs) that must never be
            // shown to the user.  Drop the chunk and continue streaming.
          }
      }
    }

    if (done) {
      // CHAT-004: transport EOF without the protocol completion marker is an
      // interrupted stream, not a successful completion. Surface it once so
      // the hook can mark the turn retryable instead of leaving the UI stuck
      // in isStreaming forever.
      if (!completed) {
        completed = true;
        const interrupted = new Error(
          "The response stream ended before the answer finished."
        );
        interrupted.name = "ChatInterruptedError";
        callbacks.onError?.(interrupted);
      }
      break;
    }
  }
}

export function chatStream(
  messages: ChatMessage[],
  callbacks: ChatStreamCallbacks,
  vaultId?: number,
  mode?: 'instant' | 'thinking',
  temperature?: number,
  retrievalMode?: string,
  citationMode?: string,
  metadataFilter?: ChatMetadataFilter,
  documentIds?: number[],
  durableTurn?: { sessionId: number; turnId: string },
): () => void {
  const abortController = new AbortController();
  const owner = captureAuthOwner();
  const principalGeneration = captureAuthPrincipalGeneration();
  let ownedReader: ReadableStreamDefaultReader<Uint8Array> | null = null;
  const isCurrent = () => !abortController.signal.aborted && isCurrentAuthOwner(owner) &&
    captureAuthPrincipalGeneration() === principalGeneration;
  const cancelReader = () => {
    const reader = ownedReader;
    ownedReader = null;
    if (!reader) return;
    try { void Promise.resolve(reader.cancel()).catch(() => {}); } catch { /* local disposal */ }
  };
  let retired = false;
  const retire = () => {
    if (retired) return;
    retired = true;
    abortController.abort();
    cancelReader();
    callbacks.onRetired?.();
  };
  owner.signal.addEventListener("abort", retire);
  const unsubscribePrincipal = subscribeAuthPrincipal(() => {
    if (captureAuthPrincipalGeneration() !== principalGeneration) retire();
  });
  let released = false;
  const release = () => {
    if (released) return;
    released = true;
    owner.signal.removeEventListener("abort", retire);
    unsubscribePrincipal();
    cancelReader();
  };
  const guardCallback = <Args extends unknown[]>(callback: ((...args: Args) => void) | undefined) =>
    (...args: Args): void => { if (isCurrent()) callback?.(...args); };
  // Every callback except onRetired (called directly by retire) must be
  // forwarded: Required<> makes a missing entry a compile error, so a new
  // ChatStreamCallbacks member cannot be silently dropped here.
  const ownedCallbacks: Required<Omit<ChatStreamCallbacks, "onRetired">> = {
    onMessage: guardCallback(callbacks.onMessage),
    onSources: guardCallback(callbacks.onSources),
    onMemories: guardCallback(callbacks.onMemories),
    onWiki: guardCallback(callbacks.onWiki),
    onKMS: guardCallback(callbacks.onKMS),
    onPublishedKmsInContext: guardCallback(callbacks.onPublishedKmsInContext),
    onCitationValidation: guardCallback(callbacks.onCitationValidation),
    onFinalContent: guardCallback(callbacks.onFinalContent),
    onCitationConfidence: guardCallback(callbacks.onCitationConfidence),
    onUnverifiableClaims: guardCallback(callbacks.onUnverifiableClaims),
    onCurrencyWarnings: guardCallback(callbacks.onCurrencyWarnings),
    onCitationEnforcement: guardCallback(callbacks.onCitationEnforcement),
    onClarification: guardCallback(callbacks.onClarification),
    onMode: guardCallback(callbacks.onMode),
    onStage: guardCallback(callbacks.onStage),
    onEvidenceCandidates: guardCallback(callbacks.onEvidenceCandidates),
    onReasoning: guardCallback(callbacks.onReasoning),
    onReasoningMetrics: guardCallback(callbacks.onReasoningMetrics),
    onFinishReason: guardCallback(callbacks.onFinishReason),
    onError: guardCallback(callbacks.onError),
    onComplete: guardCallback(callbacks.onComplete),
  };
  // Build the request body once and reuse for both the initial POST and
  // the 401 token-refresh retry path. Keeps payload shape consistent.
  const requestBody = JSON.stringify({
    messages,
    ...(vaultId != null && { vault_id: vaultId }),
    ...(mode != null && { mode }),
    ...(temperature != null && { temperature }),
    ...(retrievalMode != null && { retrieval_mode: retrievalMode }),
    ...(citationMode != null && { citation_mode: citationMode }),
    ...(metadataFilter != null && { metadata_filter: metadataFilter }),
    // Document scope (issue #514 AC-23): restricts retrieval to the scoped
    // documents' chunks. Omitted entirely when unset so old backends never
    // see an empty list.
    ...(documentIds != null && documentIds.length > 0 && { document_ids: documentIds }),
    // Durable server-side turn write (issue #553): the client's turn_id is
    // the idempotency key the server pre-writes and finalizes under. Omitted
    // when unset so pre-#553 backends never see unknown fields matter (they
    // ignore extras) and this call stays shape-compatible.
    ...(durableTurn != null && {
      session_id: durableTurn.sessionId,
      turn_id: durableTurn.turnId,
    }),
  });

  // Issue #555: bounded automatic resume for durable turns. A fetch-based
  // SSE client inherits none of EventSource's automatic last-event-id
  // tracking, so parseSSEStream records each frame's `id:` here and the
  // reconnect re-POSTs the same body with the `Last-Event-ID` header; the
  // server replays exactly the missed frames. Non-durable calls (no
  // durableTurn) keep the old behavior: the interruption surfaces
  // immediately and the hook marks the turn retryable.
  const MAX_RESUME_ATTEMPTS = 3;
  const RESUME_BACKOFF_MS = 500;
  const resumeState: SSEResumeState = { lastEventId: null };

  const startStream = async () => {
    // Holder object: the callback mutates it asynchronously, and routing the
    // flag through a property keeps the reset meaningfully observable.
    const interruptState: { error: Error | null } = { error: null };
    const wrappedCallbacks: ChatStreamCallbacks = {
      ...ownedCallbacks,
      onError: (error) => {
        if (!isCurrent()) return;
        if (error instanceof Error && error.name === "ChatInterruptedError") {
          interruptState.error = error;
          return;
        }
        ownedCallbacks.onError?.(error);
      },
    };

    for (let attempt = 0; isCurrent(); attempt++) {
      interruptState.error = null;
      try {
        // Pre-stream token refresh check: if JWT is close to expiring, refresh it first
        if (_jwtAccessToken && isTokenNearExpiry(_jwtAccessToken)) {
          const refreshedToken = await refreshAccessToken(owner);
          if (!isCurrent()) return;
          if (!refreshedToken) {
            // Refresh failed - abort
            ownedCallbacks.onError?.(new Error("Session expired. Please log in again."));
            return;
          }
        }

        // Get CSRF token for the POST request
        let csrfToken: string;
        try {
          csrfToken = await ensureCsrfToken(false, owner);
          if (!isCurrent()) return;
        } catch {
          ownedCallbacks.onError?.(new Error("Failed to get CSRF token"));
          return;
        }

        const headers: Record<string, string> = {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken,
        };
        if (_jwtAccessToken) {
          headers["Authorization"] = `Bearer ${_jwtAccessToken}`;
        }
        if (resumeState.lastEventId != null) {
          headers["Last-Event-ID"] = resumeState.lastEventId;
        }

        if (!isCurrent()) return;
        let response = await fetch(`${API_BASE_URL}/chat/stream`, {
          method: "POST",
          headers,
          body: requestBody,
          signal: abortController.signal,
        });

        let errorBody: { detail?: unknown } | null = null;
        if (!isCurrent()) return;
        if (!response.ok && response.status === 401 && _jwtAccessToken) {
          // Check error detail — only retry on token_expired, skip token_invalid/user_inactive.
          // The parsed body is retained (issue #991 review F-07): this read consumes the
          // response, so the !response.ok detail arm below reuses it instead of a second
          // json() that would throw "body already used" and silently fall back.
          errorBody = await response.json().catch(() => null);
          if (!isCurrent()) return;
          const detail = errorBody?.detail;
          const isTokenExpired = typeof detail === "string" && detail.includes("token_expired");
          const isTokenInvalid = typeof detail === "string" && (
            detail.includes("token_invalid") || detail.includes("user_inactive")
          );

          if (isTokenExpired && !isTokenInvalid) {
            // Abort-aware wait (#774 / TQ-sibling-batch-06-04): dispose()
            // during the window resolves the sleep early, and the aborted
            // check below keeps a disposed stream from firing a real
            // refreshAccessToken() after the consumer is gone.
            // Listener detached on both settle paths (PRR-003).
            await new Promise<void>((resolve) => {
              const onAbort = () => {
                abortController.signal.removeEventListener("abort", onAbort);
                clearTimeout(timer);
                resolve();
              };
              const timer = setTimeout(onAbort, 1000);
              abortController.signal.addEventListener("abort", onAbort);
            });
            if (!isCurrent()) {
              return;
            }

            const newToken = await refreshAccessToken(owner);
            if (!isCurrent()) return;
            if (newToken) {
              headers["Authorization"] = `Bearer ${newToken}`;
              // The retry's response is unread — drop the stale parse so the
              // !response.ok arm reads the retry's own body (F-07).
              errorBody = null;
              response = await fetch(`${API_BASE_URL}/chat/stream`, {
                method: "POST",
                headers,
                body: requestBody,
                signal: abortController.signal,
              });
            }
          }
        }

        if (!isCurrent()) return;
        if (!response.ok) {
          // Issue #991: a JSON error body with a NON-EMPTY string `detail`
          // (the server's named rejection, e.g. the chat cap message) is
          // surfaced to onError instead of an opaque status line. Every
          // other shape — non-JSON body, body-read failure, missing/empty/
          // non-string detail — keeps today's exact status-only message.
          // If the 401-refresh arm above already consumed and parsed the
          // body (F-07), reuse that parse instead of a second json() call.
          let detailMessage: string | null = null;
          try {
            let body: unknown;
            if (errorBody !== null) {
              body = errorBody;
            } else {
              body = await response.json();
            }
            const detail = (body as { detail?: unknown } | null)?.detail;
            if (typeof detail === "string" && detail.length > 0) {
              detailMessage = detail;
            }
          } catch {
            // Non-JSON body or the read failed: fall back to status-only.
          }
          if (detailMessage !== null) {
            const detailError = new Error(detailMessage);
            (detailError as Error & { status?: number }).status = response.status;
            throw detailError;
          }
          throw new Error(`HTTP error! status: ${response.status}`);
        }

        const reader = response.body?.getReader();
        if (!reader) {
          throw new Error("Response body is not readable");
        }

        ownedReader = reader;
        if (!isCurrent()) { cancelReader(); return; }
        try {
          await parseSSEStream(reader, wrappedCallbacks, resumeState, abortController.signal);
        } finally { cancelReader(); }
        if (!isCurrent()) return;
        if (interruptState.error == null) {
          // Completed normally, protocol error (forwarded), or user abort.
          return;
        }
      } catch (error) {
        if (!isCurrent()) return;
        if (error instanceof Error && error.name === "AbortError") {
          return;
        }
        ownedCallbacks.onError?.(
          error instanceof Error ? error : new Error(String(error))
        );
        return;
      }
      // Mid-stream interruption: resume only durable turns (the server can
      // only replay frames it persisted for a session/turn pair).
      if (durableTurn == null || attempt >= MAX_RESUME_ATTEMPTS) {
        ownedCallbacks.onError?.(interruptState.error!);
        return;
      }
      // Abort-aware backoff: dispose() during the wait resolves early; the
      // isCurrent() loop guard stops before the next request. The remaining
      // silent window while still subscribed is bounded (<= 1.5s) and
      // accepted: the turn is still making progress.
      // Listener detached on both settle paths (PRR-003).
      await new Promise<void>((resolve) => {
        const onAbort = () => {
          abortController.signal.removeEventListener("abort", onAbort);
          clearTimeout(timer);
          resolve();
        };
        const timer = setTimeout(onAbort, RESUME_BACKOFF_MS * (attempt + 1));
        abortController.signal.addEventListener("abort", onAbort);
      });
    }
  };

  if (!isCurrent()) { retire(); release(); }
  else void startStream().finally(release).catch(() => {});

  return () => { retire(); release(); };
}

// ============================================================================
// Chat History (local storage)
// ============================================================================

export function getChatHistory(): ChatHistoryItem[] {
  return storageGetChatHistory();
}

export async function saveChatHistory(history: ChatHistoryItem[]): Promise<void> {
  try {
    const success = await storageSetChatHistory(history);
    if (!success) {
      console.warn("Failed to save chat history: quota exceeded even after trimming");
    }
  } catch (err) {
    console.error("Failed to save chat history:", err);
  }
}

// ============================================================================
// Chat Sessions (API)
// ============================================================================

export async function listChatSessions(vaultId?: number): Promise<{ sessions: ChatSession[] }> {
  const response = await apiClient.get<{ sessions: ChatSession[] }>(
    "/chat/sessions",
    vaultId != null ? { params: { vault_id: vaultId } } : undefined
  );
  return response.data;
}

export async function getChatSession(sessionId: number): Promise<ChatSessionDetail> {
  const response = await apiClient.get<ChatSessionDetail>(`/chat/sessions/${sessionId}`);
  return response.data;
}

export async function createChatSession(request: CreateSessionRequest): Promise<ChatSession> {
  const response = await apiClient.post<ChatSession>("/chat/sessions", request);
  return response.data;
}

export async function addChatMessage(sessionId: number, request: AddMessageRequest): Promise<ChatSessionMessage> {
  const response = await apiClient.post<ChatSessionMessage>(`/chat/sessions/${sessionId}/messages`, request);
  return response.data;
}

/**
 * Save a turn's messages atomically in payload order (issue #507 / CHAT-005).
 * The backend inserts every row inside one transaction with monotonic seq
 * values, so a turn's user row is durably ordered before its assistant row and
 * a failed batch commits nothing (safe to retry without sibling duplication).
 *
 * PRR-005: against a backend that predates the batch endpoint (rolling
 * restart), the 404 falls back to sequential single-message saves — weaker
 * (no all-or-nothing) but keeps turns durable across the deploy window.
 */
export async function addChatMessagesBatch(
  sessionId: number,
  messages: AddMessageRequest[]
): Promise<ChatSessionMessage[]> {
  try {
    const response = await apiClient.post<{ messages: ChatSessionMessage[] }>(
      `/chat/sessions/${sessionId}/messages/batch`,
      { messages }
    );
    return response.data.messages;
  } catch (err) {
    // Issue #1078: read the status through the three-tier walk — apiClient
    // rejects with a normalized Error whose status is top-level, so the old
    // single-tier `response.status` read never saw the 404 and the fallback
    // below was dead in production.
    const status = httpStatusOf(err);
    if (status !== 404) throw err;
    const saved: ChatSessionMessage[] = [];
    for (const message of messages) {
      saved.push(await addChatMessage(sessionId, message));
    }
    return saved;
  }
}

/**
 * Best-effort lifecycle save for a pagehide event (issue #552).
 *
 * Keepalive requests cannot wait for CSRF-token discovery. Reuse the cached
 * token or the readable CSRF cookie; when both are unavailable, fail closed
 * without sending rather than fabricating credentials or starting another
 * lifecycle request. The request body is bounded to the browser keepalive
 * quota, and HTTP status failures are intentionally not retryable during
 * pagehide. Hard termination remains outside the guarantee.
 *
 * Issue #815: the response is now parsed OPPORTUNISTICALLY. When the page
 * outlives the request (bfcache restore, canceled unload), the resolved
 * save results carry the durable ids and seqs the chat store must migrate
 * so a later Retry/Edit truncate anchor covers these rows; when the page
 * dies, nobody is left to read them. Failures of any kind resolve `undefined` —
 * the keepalive contract stays best-effort and never throws, and NO
 * sequential single-message fallback is attempted during pagehide.
 */
const KEEPALIVE_BODY_LIMIT_BYTES = 64 * 1024;

export async function addChatMessagesBatchKeepalive(
  sessionId: number,
  messages: AddMessageRequest[],
): Promise<ChatSessionMessage[] | undefined> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  const csrfToken = getCsrfToken() ?? getCsrfCookie();
  if (!csrfToken) return undefined;
  headers["X-CSRF-Token"] = csrfToken;
  if (_jwtAccessToken) headers.Authorization = "Bearer " + _jwtAccessToken;

  const body = JSON.stringify({ messages });
  if (new TextEncoder().encode(body).byteLength > KEEPALIVE_BODY_LIMIT_BYTES) return undefined;

  try {
    const response = await fetch(API_BASE_URL + "/chat/sessions/" + sessionId + "/messages/batch", {
      method: "POST",
      credentials: "include",
      headers,
      body,
      keepalive: true,
    });
    if (!response.ok) return undefined;
    const data = (await response.json()) as { messages?: ChatSessionMessage[] };
    return Array.isArray(data?.messages) ? data.messages : undefined;
  } catch {
    // pagehide is best effort: there is no safe opportunity to retry.
    return undefined;
  }
}

/**
 * Persistently trim history above the given durable seq boundary
 * (issue #507 / CHAT-006). keepSeq must be the highest server-issued seq the
 * caller wants to KEEP — anchoring on the server's own seq (not a local array
 * index, PRR-020) keeps the boundary exact when local rows were never
 * persisted. keepSeq >= max seq is a no-op success; 0 clears all messages.
 */
export async function truncateChatSession(
  sessionId: number,
  keepSeq: number,
  expectedTail?: { seq: number; id: number }
): Promise<{ remaining_count: number; tail_seq: number | null }> {
  // Issue #684 (T1-13-S-05): when the client states its observed tail, the
  // body carries expected_tail_seq and the server refuses stale views (409).
  // The tail row's server id (expected_tail_id) is the ABA-proof precondition:
  // per-session seq values are MAX(seq)+1 and are reused after another writer
  // truncates and resaves the same row count, so the never-reused PRIMARY KEY
  // is what actually distinguishes the observed tail (#684 review).
  const body: {
    keep_seq: number;
    expected_tail_seq?: number;
    expected_tail_id?: number;
  } = { keep_seq: keepSeq };
  if (expectedTail && typeof expectedTail.seq === "number") {
    body.expected_tail_seq = expectedTail.seq;
  }
  if (expectedTail && Number.isFinite(expectedTail.id) && expectedTail.id > 0) {
    body.expected_tail_id = expectedTail.id;
  }
  const response = await apiClient.post<{ remaining_count: number; tail_seq: number | null }>(
    `/chat/sessions/${sessionId}/truncate`,
    body
  );
  return response.data;
}

export async function updateMessageFeedback(
  sessionId: number,
  messageId: number,
  rating: "up" | "down" | null
): Promise<ChatSessionMessage> {
  // Plain POST: the portal in front of this deployment rejects native PATCH
  // and method-override headers; the backend exposes a POST route
  // on the same path as the PATCH handler.
  const response = await apiClient.post<ChatSessionMessage>(
    `/chat/sessions/${sessionId}/messages/${messageId}/feedback`,
    { rating }
  );
  return response.data;
}

export async function updateChatSession(sessionId: number, title: string): Promise<ChatSession> {
  const response = await apiClient.put<ChatSession>(`/chat/sessions/${sessionId}`, { title });
  return response.data;
}

export async function deleteChatSession(sessionId: number): Promise<void> {
  await apiClient.delete(`/chat/sessions/${sessionId}`);
}

export interface ForkSessionResponse extends ChatSessionDetail {
  forked_from_session_id: number;
  fork_message_index: number;
}

export async function forkChatSession(
  sessionId: number,
  anchor: { through_seq: number }
): Promise<ForkSessionResponse> {
  // Issue #684 (T1-13-K-02): the fork anchors on the durable seq to include
  // (server copies rows with seq <= through_seq) instead of a client-local
  // positional index, so an unpersisted earlier turn cannot misalign the copy.
  const response = await apiClient.post<ForkSessionResponse>(
    `/chat/sessions/${sessionId}/fork`,
    { through_seq: anchor.through_seq }
  );
  return response.data;
}
