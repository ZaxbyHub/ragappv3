import type { AuthOwner } from "./api/auth-lifecycle";
import { APP_BASENAME, normalizeBasePath } from "./paths";
import { signOutChannelName } from "./general-chat-signout-channel";

export function generalChatSignOutChannel(base = APP_BASENAME): string {
  return signOutChannelName(normalizeBasePath(base));
}

export interface GeneralChatSignOutTicket {
  readonly eventId: string;
  readonly userId: number;
  readonly sessionEpoch: string;
  /** A local ordering hint, never an authorization decision. */
  readonly startedAt?: number;
  readonly unsharedEpoch?: true;
  readonly retryOf?: string;
  readonly retryOfStartedAt?: number;
}

export type GeneralChatSignOutEvent = GeneralChatSignOutTicket & (
  | { type: "account-signout"; phase: "pending" }
  | { type: "account-signout"; phase: "final"; generalChatRevoked: boolean }
  | { type: "account-signout"; phase: "session-started" }
);

export interface IncompleteGeneralChatSignOut extends GeneralChatSignOutTicket {
  readonly status: "pending" | "incomplete";
}

interface Subscription {
  listener: (event: GeneralChatSignOutEvent) => void;
  owner?: AuthOwner;
  userId?: number;
  readonly seenEventIds: Set<string>;
  readonly delivery: "all" | "peers" | "changes";
  closeTransport?: () => void;
}

const activeEpochs = new Map<number, string>();
let recoveryPrincipal: { userId: number; sessionEpoch: string } | null = null;
// Read storage on first use. Null records an explicit clear in this tab.
let peerFailure: GeneralChatSignOutTicket | null | undefined;

function clearPeerFailure(): void {
  peerFailure = null;
  try {
    window.sessionStorage.removeItem(`${generalChatSignOutChannel()}:peer-failure`);
  } catch {
    // The in-memory clear still applies when storage is unavailable.
  }
}

function rememberPeerFailure(ticket: GeneralChatSignOutTicket): void {
  const { userId, sessionEpoch, eventId } = ticket;
  peerFailure = { userId, sessionEpoch, eventId };
  try {
    window.sessionStorage.setItem(`${generalChatSignOutChannel()}:peer-failure`, JSON.stringify(peerFailure));
  } catch {
    // The notice remains available for in-app navigation in this tab.
  }
}

function selectRecoveryPrincipal(userId: number, sessionEpoch: string): void {
  recoveryPrincipal = { userId, sessionEpoch };
  try {
    window.sessionStorage.setItem(`${generalChatSignOutChannel()}:recovery`, JSON.stringify(recoveryPrincipal));
  } catch {
    // Recovery remains available for the lifetime of this tab.
  }
}

function clearRecoveryPrincipal(): void {
  recoveryPrincipal = null;
  try {
    window.sessionStorage.removeItem(`${generalChatSignOutChannel()}:recovery`);
  } catch {
    // Storage can be unavailable in private browsing.
  }
}
// A failed epoch write may leave a readable but superseded value in storage.
const supersededEpochs = new Map<number, string>();
// Transport echoes can outlive a route and its subscription.
const settledDeliveries = new Set<string>();
const supersededAttempts = new Map<string, number | null>();
const ownerEpochs = new WeakMap<AuthOwner, Map<number, string>>();
const blockedOwners = new WeakMap<AuthOwner, Set<number>>();
const signedOutEpochs = new Map<number, Set<string>>();
// An acknowledgement from one tab must never erase another session's
// failure, even when their responses arrive out of order.
const incompleteRecords = new Map<string, IncompleteGeneralChatSignOut>();
const lastInteractiveLogin = new Map<number, number>();
const subscriptions = new Set<Subscription>();
let fallbackId = 0;

const MAX_EVENT_IDS = 256;
// Old delivery cannot recreate a retired ticket after its replacement marker
// expires. Existing incomplete records are intentionally not expired.
const DELIVERY_WINDOW_MS = 24 * 60 * 60 * 1000;
let observedTime = 0;

function readDeliveryClock(raw: string | null): number | null {
  if (!raw || raw.length > 16) return null;
  const value = Number(raw);
  return Number.isSafeInteger(value) && value >= 0 && String(value) === raw ? value : null;
}

function deliveryTime(): number {
  const stored = readDeliveryClock(readStorageItem(`${generalChatSignOutChannel()}:delivery-clock`));
  observedTime = Math.max(observedTime, Date.now(), stored ?? 0);
  return observedTime;
}

function deliveryExpired(ticket: GeneralChatSignOutTicket): boolean {
  return ticket.startedAt !== undefined && deliveryTime() - ticket.startedAt > DELIVERY_WINDOW_MS;
}

export function rememberGeneralChatSignOut(owner: AuthOwner, userId: number, sessionEpoch?: string): void {
  if (!isValidUserId(userId)) return;
  const epoch = sessionEpoch ?? bindGeneralChatSession(owner, userId);
  if (!isValidOpaqueId(epoch)) return;
  const ownerBlocked = blockedOwners.get(owner) ?? new Set<number>();
  ownerBlocked.add(userId);
  blockedOwners.set(owner, ownerBlocked);
  const epochs = signedOutEpochs.get(userId) ?? new Set<string>();
  epochs.add(epoch);
  signedOutEpochs.set(userId, epochs);
}

export function isGeneralChatSignedOut(owner: AuthOwner, userId: number): boolean {
  if (!isValidUserId(userId)) return true;
  if (blockedOwners.get(owner)?.has(userId)) return true;
  const epoch = bindGeneralChatSession(owner, userId);
  if (signedOutEpochs.get(userId)?.has(epoch)) return true;
  return getIncompleteGeneralChatSignOut(userId)?.sessionEpoch === epoch;
}

/** Bind this tab's auth owner to the shared, noncredential account epoch. */
export function bindGeneralChatSession(owner: AuthOwner, userId: number): string {
  let epoch = getCurrentSessionEpoch(userId);
  if (!isValidOpaqueId(epoch)) {
    epoch = createOpaqueId();
    writeSessionEpoch(userId, epoch);
    publishEvent({
      type: "account-signout",
      phase: "session-started",
      userId,
      sessionEpoch: epoch,
      eventId: `session-${epoch}`,
    });
  } else {
    activeEpochs.set(userId, epoch);
  }
  const byUser = ownerEpochs.get(owner) ?? new Map<number, string>();
  byUser.set(userId, epoch);
  ownerEpochs.set(owner, byUser);
  return epoch;
}

/** Start a new interactive session only after its login has fully succeeded. */
export function activateGeneralChatSession(owner: AuthOwner, userId: number): string {
  clearRecoveryPrincipal();
  clearPeerFailure();
  const epoch = createOpaqueId();
  lastInteractiveLogin.set(userId, Date.now());
  writeSessionEpoch(userId, epoch);
  clearStaleIncompleteForUser(userId, epoch);
  const byUser = ownerEpochs.get(owner) ?? new Map<number, string>();
  byUser.set(userId, epoch);
  ownerEpochs.set(owner, byUser);
  publishEvent({
    type: "account-signout",
    phase: "session-started",
    userId,
    sessionEpoch: epoch,
    eventId: `session-${epoch}`,
  });
  return epoch;
}

export function beginGeneralChatSignOut(owner: AuthOwner, userId: number): GeneralChatSignOutTicket | null {
  if (!isValidUserId(userId)) return null;
  const sessionEpoch = bindGeneralChatSession(owner, userId);
  selectRecoveryPrincipal(userId, sessionEpoch);
  const prior = getIncompleteGeneralChatSignOut(userId);
  const startedAt = deliveryTime();
  // Retry a failed attempt, or one whose sender disappeared before
  // reporting a result. Leave live peers' tickets intact.
  const retry = prior && (prior.status === "incomplete" ||
    (prior.startedAt === undefined || startedAt - prior.startedAt >= 15_000));
  const ticket: GeneralChatSignOutTicket = {
    eventId: createOpaqueId(),
    userId,
    sessionEpoch,
    startedAt,
    ...(readStorageItem(sessionEpochKey(userId)) !== sessionEpoch ? { unsharedEpoch: true } : {}),
    ...(retry ? { retryOf: prior.eventId, ...(prior.startedAt !== undefined ? { retryOfStartedAt: prior.startedAt } : {}) } : {}),
  };
  rememberAttempt(ticket, "pending");
  supersedePriorAttempt(ticket);
  rememberGeneralChatSignOut(owner, userId, sessionEpoch);
  publishEvent({ type: "account-signout", phase: "pending", ...ticket });
  return ticket;
}

/** Publish a peer outcome only while the logout's reserved owner and epoch remain current. */
export function finishGeneralChatSignOut(
  owner: AuthOwner,
  ticket: GeneralChatSignOutTicket,
  generalChatRevoked: boolean,
): boolean {
  if (owner.signal.aborted || !isValidTicket(ticket) || deliveryExpired(ticket)) return false;
  if (getCurrentSessionEpoch(ticket.userId) !== ticket.sessionEpoch || isSupersededAttempt(ticket)) return false;

  if (generalChatRevoked) removeAttempt(ticket.userId, ticket.eventId);
  else rememberAttempt(ticket, "incomplete");
  publishEvent({
    type: "account-signout",
    phase: "final",
    ...ticket,
    generalChatRevoked,
  });
  return !generalChatRevoked || !getIncompleteGeneralChatSignOut(ticket.userId);
}

export function getIncompleteGeneralChatSignOut(userId?: number): IncompleteGeneralChatSignOut | null {
  if (userId !== undefined && !isValidUserId(userId)) return null;
  let pending: IncompleteGeneralChatSignOut | null = null;
  for (const record of storedAttempts(userId)) {
    if (record.sessionEpoch !== getCurrentSessionEpoch(record.userId)) continue;
    if (record.status === "incomplete") return record;
    pending ??= record;
  }
  return pending;
}

export function hasIncompleteGeneralChatSignOut(userId?: number): boolean {
  return getIncompleteGeneralChatSignOut(userId) !== null;
}

/** Only recover the account this tab signed out, never an unrelated stored marker. */
export function getRecoverableGeneralChatSignOut(): IncompleteGeneralChatSignOut | null {
  let principal = recoveryPrincipal;
  if (!principal) {
    try {
      const value: unknown = JSON.parse(window.sessionStorage.getItem(`${generalChatSignOutChannel()}:recovery`) ?? "null");
      if (value && typeof value === "object" && "userId" in value && "sessionEpoch" in value &&
          isValidUserId(value.userId) && isValidOpaqueId(value.sessionEpoch)) {
        principal = { userId: value.userId, sessionEpoch: value.sessionEpoch };
      }
    } catch {
      // A missing or malformed tab-local selection cannot identify an account.
    }
  }
  if (!principal) return null;
  const record = getIncompleteGeneralChatSignOut(principal.userId);
  return record?.sessionEpoch === principal.sessionEpoch ? record : null;
}

/** A peer notice is informational and never selects an account for retry. */
export function getPeerGeneralChatSignOutFailure(): number | null {
  let ticket: unknown = peerFailure;
  if (ticket === undefined) {
    try {
      ticket = JSON.parse(window.sessionStorage.getItem(`${generalChatSignOutChannel()}:peer-failure`) ?? "null");
    } catch {
      return null;
    }
  }
  if (!ticket || typeof ticket !== "object" || !isValidTicket(ticket as GeneralChatSignOutTicket)) return null;
  const selected = ticket as GeneralChatSignOutTicket;
  if (getCurrentSessionEpoch(selected.userId) !== selected.sessionEpoch) return null;
  return storedAttempts(selected.userId).some(record => record.eventId === selected.eventId &&
    record.sessionEpoch === selected.sessionEpoch && record.status === "incomplete") ? selected.userId : null;
}

/** Backwards-compatible entry point for callers that only need to signal start. */
export function publishGeneralChatSignOut(userId: number): GeneralChatSignOutTicket | null {
  return beginGeneralChatSignOut({ id: -1, signal: new AbortController().signal }, userId);
}

export function subscribeGeneralChatSignOut(
  listener: (event: GeneralChatSignOutEvent) => void,
  owner?: AuthOwner,
  userId?: number,
  delivery: Subscription["delivery"] = "all",
): () => void {
  const subscription: Subscription = { listener, owner, userId, delivery, seenEventIds: new Set(settledDeliveries) };
  subscriptions.add(subscription);

  let channel: BroadcastChannel | undefined;
  try {
    if (typeof BroadcastChannel !== "undefined") {
      channel = new BroadcastChannel(generalChatSignOutChannel());
      channel.addEventListener("message", (message: MessageEvent<unknown>) =>
        receiveFor(subscription, message.data, false, true));
    }
  } catch {
    channel = undefined;
  }

  const handleStorage = (event: StorageEvent) => {
    if (!event.key || event.newValue === null) return;
    const prefix = messagePrefix();
    if (event.key.startsWith(prefix)) {
      receiveFor(subscription, parseMessage(event.newValue));
      return;
    }

    const expectedEpochKey = userId === undefined ? null : sessionEpochKey(userId);
    if (owner && userId !== undefined && event.key === expectedEpochKey && isValidOpaqueId(event.newValue)) {
      const currentEpoch = getCurrentSessionEpoch(userId);
      if (currentEpoch === event.newValue) {
        setOwnerEpoch(owner, userId, currentEpoch);
        clearStaleIncompleteForUser(userId, currentEpoch);
        receiveFor(subscription, {
          type: "account-signout",
          phase: "session-started",
          userId,
          sessionEpoch: currentEpoch,
          eventId: `session-${currentEpoch}`,
        });
      }
    }
  };

  if (typeof window !== "undefined") window.addEventListener("storage", handleStorage);

  subscription.closeTransport = () => {
    if (typeof window !== "undefined") window.removeEventListener("storage", handleStorage);
    try {
      channel?.close();
    } catch {
      // Closing a broken channel should not retain the subscriber.
    }
  };

  return () => {
    subscription.closeTransport?.();
    subscriptions.delete(subscription);
  };
}

function publishEvent(event: GeneralChatSignOutEvent): void {
  for (const subscription of subscriptions) receiveFor(subscription, event, true);

  try {
    if (typeof BroadcastChannel !== "undefined") {
      const channel = new BroadcastChannel(generalChatSignOutChannel());
      channel.postMessage(event);
      channel.close();
    }
  } catch {
    // The storage-event route below is the fallback when BroadcastChannel is unavailable.
  }

  const storage = getLocalStorage();
  if (!storage) return;
  const key = `${messagePrefix()}${event.eventId}`;
  try {
    storage.setItem(key, JSON.stringify(event));
    storage.removeItem(key);
  } catch {
    // Cross-tab notification is best effort and carries no credentials.
  }
}

function receiveFor(subscription: Subscription, value: unknown, local = false, broadcast = false): void {
  const incoming = typeof value === "string" ? parseMessage(value) : value;
  if (!isGeneralChatSignOutEvent(incoming)) return;
  if (incoming.phase !== "session-started" && deliveryExpired(incoming)) return;
  const current = getCurrentSessionEpoch(incoming.userId);
  let event = incoming;
  if (current !== incoming.sessionEpoch) {
    // Without readable storage two tabs bind different random epochs. Only a
    // sign-out broadcast can close this view. A peer can never sign us in.
    if (!broadcast || !current || incoming.phase === "session-started" ||
        (readStorageItem(sessionEpochKey(incoming.userId)) && !incoming.unsharedEpoch)) return;
    const signedInAt = lastInteractiveLogin.get(incoming.userId);
    if (signedInAt !== undefined && (incoming.startedAt ?? 0) <= signedInAt) return;
    event = { ...incoming, sessionEpoch: current };
  }
  if (event.phase !== "session-started" && isSupersededAttempt(event)) return;
  // A ticket keeps its ID from pending to final. Collapse the two transports
  // per phase, and never let late pending delivery undo a completed outcome.
  const ticketKey = `${event.userId}:${event.sessionEpoch}:${event.eventId}`;
  const deliveryKey = `${event.phase}:${ticketKey}`;
  if (subscription.seenEventIds.has(deliveryKey)) return;
  if (event.phase === "pending" && subscription.seenEventIds.has(`final:${ticketKey}`)) return;
  rememberEventId(subscription.seenEventIds, deliveryKey);
  if (event.phase === "final") rememberEventId(settledDeliveries, deliveryKey);
  if (subscription.owner && subscription.userId === event.userId) {
    if (event.phase === "session-started") {
      setOwnerEpoch(subscription.owner, event.userId, event.sessionEpoch);
      clearStaleIncompleteForUser(event.userId, event.sessionEpoch);
    } else {
      rememberGeneralChatSignOut(subscription.owner, event.userId, event.sessionEpoch);
    }
  }

  if (event.phase !== "session-started") {
    // A peer can receive the retry's final result before its pending event.
    supersedePriorAttempt(event);
    markSignedOutEpoch(event.userId, event.sessionEpoch);
    if (event.phase === "pending") {
      rememberAttempt(event, "pending");
    } else if (event.generalChatRevoked) {
      removeAttempt(event.userId, event.eventId);
      // A successful retry can retire the displayed ticket while another
      // attempt is pending. State observers need to re-read their ticket,
      // but an all-clear would cancel unrelated subscribers' recovery timers.
      if (subscription.delivery !== "changes" && getIncompleteGeneralChatSignOut(event.userId)) return;
    } else {
      rememberAttempt(event, "incomplete");
      if (!local) rememberPeerFailure(event);
    }
  }

  // Mark local delivery seen even for peer-only views. Another channel
  // in this document may receive a delayed copy of our own message.
  if (!local || subscription.delivery !== "peers") subscription.listener(event);
}

function isGeneralChatSignOutEvent(value: unknown): value is GeneralChatSignOutEvent {
  if (!value || typeof value !== "object") return false;
  const candidate = value as Partial<GeneralChatSignOutEvent>;
  if (
    candidate.type !== "account-signout" ||
    !isValidUserId(candidate.userId) ||
    !isValidOpaqueId(candidate.sessionEpoch) ||
    !isValidOpaqueId(candidate.eventId) ||
    (candidate.startedAt !== undefined && (!Number.isSafeInteger(candidate.startedAt) || candidate.startedAt < 0)) ||
    (candidate.unsharedEpoch !== undefined && candidate.unsharedEpoch !== true) ||
    (candidate.retryOf !== undefined && !isValidOpaqueId(candidate.retryOf)) ||
    (candidate.retryOfStartedAt !== undefined &&
      (!candidate.retryOf || !Number.isSafeInteger(candidate.retryOfStartedAt) || candidate.retryOfStartedAt < 0))
  ) return false;
  if (candidate.phase === "pending" || candidate.phase === "session-started") return true;
  return candidate.phase === "final" && typeof candidate.generalChatRevoked === "boolean";
}

function parseMessage(value: string): unknown {
  try {
    return JSON.parse(value) as unknown;
  } catch {
    return null;
  }
}

function isValidTicket(value: GeneralChatSignOutTicket): boolean {
  return isValidUserId(value.userId) && isValidOpaqueId(value.sessionEpoch) && isValidOpaqueId(value.eventId);
}

function isValidUserId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function isValidOpaqueId(value: unknown): value is string {
  return typeof value === "string" && value.length >= 8 && value.length <= 128;
}

function setOwnerEpoch(owner: AuthOwner, userId: number, epoch: string): void {
  const byUser = ownerEpochs.get(owner) ?? new Map<number, string>();
  byUser.set(userId, epoch);
  ownerEpochs.set(owner, byUser);
}

function markSignedOutEpoch(userId: number, epoch: string): void {
  const epochs = signedOutEpochs.get(userId) ?? new Set<string>();
  epochs.add(epoch);
  signedOutEpochs.set(userId, epochs);
}

function rememberEventId(seenEventIds: Set<string>, eventId: string): void {
  seenEventIds.add(eventId);
  if (seenEventIds.size > MAX_EVENT_IDS) {
    const oldest = seenEventIds.values().next().value;
    if (oldest !== undefined) seenEventIds.delete(oldest);
  }
}

function getCurrentSessionEpoch(userId: number): string | undefined {
  const stored = readStorageItem(sessionEpochKey(userId));
  if (isValidOpaqueId(stored)) {
    if (supersededEpochs.get(userId) === stored) return activeEpochs.get(userId);
    supersededEpochs.delete(userId);
    activeEpochs.set(userId, stored);
    return stored;
  }
  return activeEpochs.get(userId);
}

function writeSessionEpoch(userId: number, epoch: string): void {
  const key = sessionEpochKey(userId);
  const previous = readStorageItem(key);
  activeEpochs.set(userId, epoch);
  try {
    getLocalStorage()?.setItem(key, epoch);
  } catch {
    // The in-memory epoch still protects this page when storage is disabled.
  }
  if (isValidOpaqueId(previous) && previous !== epoch && readStorageItem(key) !== epoch) {
    supersededEpochs.set(userId, previous);
  } else {
    supersededEpochs.delete(userId);
  }
}

function rememberAttempt(ticket: GeneralChatSignOutTicket, status: "pending" | "incomplete"): void {
  // Project only ticket fields, never arbitrary message properties.
  const { userId, eventId, sessionEpoch, startedAt, unsharedEpoch, retryOf } = ticket;
  const record: IncompleteGeneralChatSignOut = {
    userId, eventId, sessionEpoch, status,
    ...(startedAt !== undefined ? { startedAt } : {}),
    ...(unsharedEpoch ? { unsharedEpoch } : {}),
    ...(retryOf ? { retryOf } : {}),
  };
  const key = incompleteKey(userId, eventId);
  try {
    const storage = getLocalStorage();
    if (storage) {
      const encoded = JSON.stringify(record);
      storage.setItem(key, encoded);
      if (storage.getItem(key) === encoded) {
        incompleteRecords.delete(key);
        return;
      }
    }
  } catch {
    // Read and write permissions need not match.
  }
  incompleteRecords.set(key, record);
}

function storedKeys(storage: Storage | undefined, prefix: string): string[] {
  if (!storage) return [];
  // Storage.key() also works when stored entries aren't enumerable object
  // properties. Snapshot the matching names before removing any entries.
  const keys: string[] = [];
  const length = storage.length;
  for (let index = 0; index < length; index += 1) {
    const key = storage.key(index);
    if (key?.startsWith(prefix)) keys.push(key);
  }
  return keys;
}

function storedAttempts(userId?: number): IncompleteGeneralChatSignOut[] {
  const records = new Map<string, IncompleteGeneralChatSignOut>();
  const prefix = userId === undefined ? incompletePrefix() : incompletePrefix() + userId + ":";
  const storage = getLocalStorage();
  try {
    for (const key of storedKeys(storage, prefix)) {
      const raw = readStorageItem(key);
      if (!raw || raw.length > 2_048) continue;
      const record = parseMessage(raw) as Partial<IncompleteGeneralChatSignOut> | null;
      if (!record || !isValidUserId(record.userId) || !isValidOpaqueId(record.eventId) ||
          !isValidOpaqueId(record.sessionEpoch) || key !== incompleteKey(record.userId, record.eventId) ||
          (record.status !== "pending" && record.status !== "incomplete") ||
          (record.startedAt !== undefined && !Number.isSafeInteger(record.startedAt))) continue;
      records.set(key, record as IncompleteGeneralChatSignOut);
    }
  } catch {
    // Some privacy settings prevent storage enumeration.
  }
  for (const [key, record] of incompleteRecords) {
    if (key.startsWith(prefix)) records.set(key, record);
  }
  return [...records.values()].filter(record => !isSupersededAttempt(record));
}

function removeAttempt(userId: number, eventId: string): void {
  const key = incompleteKey(userId, eventId);
  incompleteRecords.delete(key);
  try {
    getLocalStorage()?.removeItem(key);
  } catch {
    // Read-only storage cannot be cleared by this tab.
  }
}

function supersededPrefix(userId: number): string {
  return `${generalChatSignOutChannel()}:replaced:${userId}:`;
}

function isSupersededAttempt(ticket: GeneralChatSignOutTicket): boolean {
  const key = supersededPrefix(ticket.userId) + ticket.eventId;
  const stored = readStorageItem(key);
  const marker = stored ? parseMessage(stored) as { epoch?: unknown } | null : null;
  return supersededAttempts.has(JSON.stringify([key, ticket.sessionEpoch])) ||
    stored === ticket.sessionEpoch || marker?.epoch === ticket.sessionEpoch;
}

function pruneReplacementMarkers(userId: number): void {
  const now = deliveryTime();
  for (const [key, expiresAt] of supersededAttempts) {
    if (expiresAt !== null && expiresAt < now) supersededAttempts.delete(key);
  }
  const storage = getLocalStorage();
  if (!storage) return;
  const clockKey = `${generalChatSignOutChannel()}:delivery-clock`;
  try {
    // Do not remove durable protection unless the expiry cutoff is durable.
    const clock = readDeliveryClock(storage.getItem(clockKey));
    if (clock === null || clock < now) storage.setItem(clockKey, String(now));
    const confirmed = readDeliveryClock(storage.getItem(clockKey));
    if (confirmed === null || confirmed < now) return;
    for (const key of storedKeys(storage, supersededPrefix(userId))) {
      const raw = storage.getItem(key);
      const marker = raw ? parseMessage(raw) as { expiresAt?: unknown } | null : null;
      if (typeof marker?.expiresAt === "number" && Number.isSafeInteger(marker.expiresAt) && marker.expiresAt < now) {
        const eventId = key.slice(supersededPrefix(userId).length);
        const attemptKey = incompleteKey(userId, eventId);
        storage.removeItem(attemptKey);
        if (storage.getItem(attemptKey) !== null) continue;
        storage.removeItem(key);
      }
    }
  } catch {
    // Retain markers if the clock or marker deletion cannot be persisted.
  }
}

function supersedePriorAttempt(ticket: GeneralChatSignOutTicket): void {
  const { userId, sessionEpoch, retryOf } = ticket;
  if (!isValidOpaqueId(retryOf) || retryOf === ticket.eventId) return;
  pruneReplacementMarkers(userId);
  // Keep each replacement independent. A delayed failure must not recreate the
  // old record after a successful retry, even across a reload or route change.
  const key = supersededPrefix(userId) + retryOf;
  const expiresAt = ticket.retryOfStartedAt === undefined ? undefined : ticket.retryOfStartedAt + DELIVERY_WINDOW_MS;
  supersededAttempts.set(JSON.stringify([key, sessionEpoch]),
    expiresAt !== undefined && Number.isSafeInteger(expiresAt) ? expiresAt : null);
  try {
    getLocalStorage()?.setItem(key, expiresAt !== undefined && Number.isSafeInteger(expiresAt)
      ? JSON.stringify({ epoch: sessionEpoch, expiresAt })
      : sessionEpoch);
  } catch {
    // The bounded in-memory record still protects this tab.
  }
  removeAttempt(userId, retryOf);
}

function clearStaleIncompleteForUser(userId: number, currentEpoch: string): void {
  for (const record of storedAttempts(userId)) {
    if (record.sessionEpoch !== currentEpoch) removeAttempt(userId, record.eventId);
  }
  const storage = getLocalStorage();
  const prefix = supersededPrefix(userId);
  try {
    for (const key of storedKeys(storage, prefix)) {
      const raw = readStorageItem(key);
      const marker = raw ? parseMessage(raw) as { epoch?: unknown } | null : null;
      if (raw !== currentEpoch && marker?.epoch !== currentEpoch) storage?.removeItem(key);
    }
  } catch {
    // Old markers are scoped to their epoch and cannot affect a new login.
  }
}

function sessionEpochKey(userId: number): string {
  return `${generalChatSignOutChannel()}:session:${userId}`;
}

function incompleteKey(userId: number, eventId: string): string {
  return incompletePrefix() + userId + ":" + eventId;
}

function incompletePrefix(): string {
  return `${generalChatSignOutChannel()}:incomplete:`;
}

function messagePrefix(): string {
  return `${generalChatSignOutChannel()}:event:`;
}

function readStorageItem(key: string): string | null {
  try {
    return getLocalStorage()?.getItem(key) ?? null;
  } catch {
    // Some privacy settings allow the Storage object but reject access.
    return null;
  }
}

function getLocalStorage(): Storage | undefined {
  try {
    if (typeof window === "undefined") return undefined;
    return window.localStorage;
  } catch {
    return undefined;
  }
}

function createOpaqueId(): string {
  try {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") return crypto.randomUUID();
    if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
    }
  } catch {
    // Use a noncredential uniqueness fallback below.
  }
  fallbackId += 1;
  return `${Date.now().toString(36)}-${fallbackId.toString(36)}-${Math.random().toString(36).slice(2)}`;
}
