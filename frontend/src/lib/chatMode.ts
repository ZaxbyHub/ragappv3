export type ChatMode = "instant" | "thinking";

export interface ChatModeInputs {
  /** Persisted user preference. ``null`` / ``undefined`` means "follow default". */
  stored: ChatMode | null | undefined;
  /** Backend-configured default mode. */
  defaultMode: ChatMode | null | undefined;
  thinkingHealthy: boolean;
  instantHealthy: boolean;
}

/**
 * Resolve which chat mode will actually run, applying health-based fallback.
 *
 * Must be the single source of truth for both the Composer's displayed
 * highlight and the request payload sent by useSendMessage so the user
 * never sees one mode while another is silently used.
 */
export function computeEffectiveChatMode(inputs: ChatModeInputs): ChatMode {
  const desired = desiredChatMode(inputs.stored, inputs.defaultMode);
  if (desired === "instant" && !inputs.instantHealthy && inputs.thinkingHealthy) {
    return "thinking";
  }
  if (desired === "thinking" && !inputs.thinkingHealthy && inputs.instantHealthy) {
    return "instant";
  }
  return desired;
}

/** The mode the user asked for: the pin, else the default, else "thinking". */
function desiredChatMode(
  stored: ChatMode | null | undefined,
  defaultMode: ChatMode | null | undefined,
): ChatMode {
  return stored ?? defaultMode ?? "thinking";
}

/**
 * Issue #1254: the LLM health is KNOWN once a probe has completed; before
 * that (`lastCheckedAt === null`) it is unknown, not down. Usable directly as
 * a `useLlmHealthStore` selector.
 */
export function isLlmHealthKnown(health: { lastCheckedAt: number | null }): boolean {
  return health.lastCheckedAt !== null;
}

/** Raw store values the chat-mode rule reads (at render or at send time). */
export interface ChatModeSources {
  /** Persisted pin (`useChatModeStore.chatMode`). */
  stored: ChatMode | null | undefined;
  /** `settings.default_chat_mode`; `undefined` until settings load. */
  serverDefault: ChatMode | null | undefined;
  /** `isLlmHealthKnown(health)`. */
  healthKnown: boolean;
  thinkingProbe: boolean;
  instantProbe: boolean;
}

export interface ResolvedChatModeInputs extends ChatModeInputs {
  /** The mode asked for before any health fallback. */
  desired: ChatMode;
  /** The server default, assumed "thinking" until settings load. */
  serverDefaultMode: ChatMode;
  /** False until settings load: a mode click then always pins. */
  serverDefaultKnown: boolean;
}

/**
 * Review F-009 (PR #1263): the ONE place that turns store state into
 * computeEffectiveChatMode inputs, shared by the Composer (highlight, titles,
 * pin release) and useSendMessage (request payload) so they cannot drift.
 * Issue #1254 rules: the default is the server's saved value; an unknown
 * health state (never probed) counts as healthy, so it applies no fallback
 * and disables nothing.
 */
export function resolveChatModeInputs(sources: ChatModeSources): ResolvedChatModeInputs {
  return {
    stored: sources.stored,
    defaultMode: sources.serverDefault,
    thinkingHealthy: !sources.healthKnown || sources.thinkingProbe,
    instantHealthy: !sources.healthKnown || sources.instantProbe,
    desired: desiredChatMode(sources.stored, sources.serverDefault),
    serverDefaultMode: desiredChatMode(null, sources.serverDefault),
    serverDefaultKnown: sources.serverDefault !== undefined,
  };
}
