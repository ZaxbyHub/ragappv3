import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AuthOwner } from "./api/auth-lifecycle";
import {
  activateGeneralChatSession,
  beginGeneralChatSignOut,
  bindGeneralChatSession,
  finishGeneralChatSignOut,
  generalChatSignOutChannel,
  getIncompleteGeneralChatSignOut,
  getRecoverableGeneralChatSignOut,
  isGeneralChatSignedOut,
  rememberGeneralChatSignOut,
  subscribeGeneralChatSignOut,
  type GeneralChatSignOutEvent,
} from "./general-chat-signout";

class FakeBroadcastChannel {
  static instances: FakeBroadcastChannel[] = [];
  readonly posted: unknown[] = [];
  readonly messageListeners = new Set<(event: MessageEvent<unknown>) => void>();
  closed = false;

  constructor(readonly name: string) {
    FakeBroadcastChannel.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent<unknown>) => void): void {
    if (type === "message") this.messageListeners.add(listener);
  }

  removeEventListener(type: string, listener: (event: MessageEvent<unknown>) => void): void {
    if (type === "message") this.messageListeners.delete(listener);
  }

  postMessage(message: unknown): void {
    this.posted.push(message);
  }

  close(): void {
    this.closed = true;
  }

  emit(data: unknown): void {
    for (const listener of this.messageListeners) listener({ data } as MessageEvent<unknown>);
  }
}

let nextUserId = 200;
let nextOwnerId = 1;

function createOwner(): AuthOwner {
  return { id: nextOwnerId++, signal: new AbortController().signal };
}

function dispatchStorageEvent(event: GeneralChatSignOutEvent): void {
  window.dispatchEvent(new StorageEvent("storage", {
    key: `${generalChatSignOutChannel()}:event:${event.eventId}`,
    newValue: JSON.stringify(event),
  }));
}

function installPersistentStorage(): Storage {
  // The shared localStorage stub discards writes. Keep a test-owned store
  // that survives a fresh module import and has independently mockable methods.
  const entries = new Map<string, string>();
  const storage: Storage = {
    get length() { return entries.size; },
    clear: () => entries.clear(),
    getItem: (key) => entries.get(key) ?? null,
    key: (index) => [...entries.keys()][index] ?? null,
    removeItem: (key) => { entries.delete(key); },
    setItem: (key, value) => { entries.set(key, value); },
  };
  vi.stubGlobal("localStorage", storage);
  expect(window.localStorage).toBe(storage);
  return storage;
}

describe("General Chat cross-tab sign-out feedback", () => {
  beforeEach(() => {
    FakeBroadcastChannel.instances = [];
    localStorage.clear();
    vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
    vi.unstubAllGlobals();
  });

  it("restores only this tab's recovery account after a fresh module load", async () => {
    installPersistentStorage();
    const owner = createOwner();
    const userId = nextUserId++;
    activateGeneralChatSession(owner, userId);
    const ticket = beginGeneralChatSignOut(owner, userId)!;
    finishGeneralChatSignOut(owner, ticket, false);
    expect(getRecoverableGeneralChatSignOut()?.eventId).toBe(ticket.eventId);
    vi.resetModules();
    const fresh = await import("./general-chat-signout");
    expect(fresh.getRecoverableGeneralChatSignOut()?.eventId).toBe(ticket.eventId);
    fresh.activateGeneralChatSession(createOwner(), nextUserId++);
    expect(fresh.getRecoverableGeneralChatSignOut()).toBeNull();
  });

  it("restores a peer notice across reload without granting retry authority", async () => {
    installPersistentStorage();
    const owner = createOwner();
    const userId = nextUserId++;
    const epoch = activateGeneralChatSession(owner, userId);
    const stop = subscribeGeneralChatSignOut(vi.fn(), owner, userId, "peers");
    dispatchStorageEvent({ type: "account-signout", phase: "final", userId, sessionEpoch: epoch,
      eventId: "peer-observed", generalChatRevoked: false });
    stop();
    vi.resetModules();
    const fresh = await import("./general-chat-signout");
    expect(fresh.getPeerGeneralChatSignOutFailure()).toBe(userId);
    expect(fresh.getRecoverableGeneralChatSignOut()).toBeNull();
    fresh.activateGeneralChatSession(createOwner(), nextUserId++);
    expect(fresh.getPeerGeneralChatSignOutFailure()).toBeNull();
  });

  it.each(["NaN", "Infinity", "1e20", " 123", "9007199254740992"])(
    "retains replacement protection when malformed clock %s cannot be repaired", async (malformed) => {
      const storage = installPersistentStorage();
      const clock = vi.spyOn(Date, "now").mockReturnValue(1_000_000_000_000);
      vi.resetModules();
      const fresh = await import("./general-chat-signout");
      const userId = nextUserId++;
      const owner = createOwner();
      fresh.activateGeneralChatSession(owner, userId);
      const old = fresh.beginGeneralChatSignOut(owner, userId)!;
      fresh.finishGeneralChatSignOut(owner, old, false);
      const retry = fresh.beginGeneralChatSignOut(owner, userId)!;
      fresh.finishGeneralChatSignOut(owner, retry, true);
      const prefix = fresh.generalChatSignOutChannel();
      const markerKey = `${prefix}:replaced:${userId}:${old.eventId}`;
      const clockKey = `${prefix}:delivery-clock`;
      storage.setItem(clockKey, malformed);
      const write = storage.setItem.bind(storage);
      vi.spyOn(storage, "setItem").mockImplementation((key, value) => {
        if (key !== clockKey) write(key, value);
      });
      clock.mockReturnValue(old.startedAt! + 24 * 60 * 60 * 1000 + 1);
      const next = fresh.beginGeneralChatSignOut(owner, userId)!;
      fresh.finishGeneralChatSignOut(owner, next, false);
      fresh.beginGeneralChatSignOut(owner, userId);
      expect(storage.getItem(markerKey)).not.toBeNull();
      clock.mockReturnValue(old.startedAt!);
      vi.resetModules();
      const reloaded = await import("./general-chat-signout");
      const listener = vi.fn();
      const unsubscribe = reloaded.subscribeGeneralChatSignOut(listener);
      try {
        dispatchStorageEvent({ ...old, type: "account-signout", phase: "final", generalChatRevoked: false });
        expect(listener).not.toHaveBeenCalled();
        expect(reloaded.getIncompleteGeneralChatSignOut(userId)?.eventId).not.toBe(old.eventId);
      } finally { unsubscribe(); }
    },
  );

  it("prunes expired replacement markers without reviving a delayed delivery or losing concurrent attempts", async () => {
    const storage = installPersistentStorage();
    const clock = vi.spyOn(Date, "now").mockReturnValue(1_000_000_000_000);
    vi.resetModules();
    const fresh = await import("./general-chat-signout");
    const userId = nextUserId++;
    const owner = createOwner();
    fresh.activateGeneralChatSession(owner, userId);
    const first = fresh.beginGeneralChatSignOut(owner, userId)!;
    const concurrent = fresh.beginGeneralChatSignOut(owner, userId)!;
    expect(concurrent.retryOf).toBeUndefined();
    fresh.finishGeneralChatSignOut(createOwner(), first, false);
    const retry = fresh.beginGeneralChatSignOut(createOwner(), userId)!;
    expect(retry.retryOf).toBe(first.eventId);
    fresh.finishGeneralChatSignOut(createOwner(), retry, true);
    expect(fresh.getIncompleteGeneralChatSignOut(userId)?.eventId).toBe(concurrent.eventId);

    clock.mockReturnValue(first.startedAt! + 24 * 60 * 60 * 1000 + 1);
    const next = fresh.beginGeneralChatSignOut(createOwner(), userId)!;
    expect(next.retryOf).toBe(concurrent.eventId);
    fresh.finishGeneralChatSignOut(createOwner(), next, false);
    const last = fresh.beginGeneralChatSignOut(createOwner(), userId)!;
    fresh.finishGeneralChatSignOut(createOwner(), last, true);
    const markerKey = `${fresh.generalChatSignOutChannel()}:replaced:${userId}:${first.eventId}`;
    expect(storage.getItem(markerKey)).toBeNull();
    const listener = vi.fn();
    const stop = fresh.subscribeGeneralChatSignOut(listener, createOwner(), userId);
    try {
      dispatchStorageEvent({ ...first, type: "account-signout", phase: "pending" });
      dispatchStorageEvent({ ...first, type: "account-signout", phase: "final", generalChatRevoked: false });
      expect(fresh.finishGeneralChatSignOut(createOwner(), first, false)).toBe(false);
      expect(fresh.getIncompleteGeneralChatSignOut(userId)).toBeNull();
      expect(listener).not.toHaveBeenCalled();
    } finally {
      stop();
    }
    clock.mockReturnValue(first.startedAt!);
    vi.resetModules();
    const reloaded = await import("./general-chat-signout");
    const afterReload = vi.fn();
    const stopReloaded = reloaded.subscribeGeneralChatSignOut(afterReload);
    try {
      dispatchStorageEvent({ ...first, type: "account-signout", phase: "final", generalChatRevoked: false });
      expect(afterReload).not.toHaveBeenCalled();
      expect(reloaded.getIncompleteGeneralChatSignOut(userId)).toBeNull();
    } finally {
      stopReloaded();
    }
  });

  it("expires old replacement markers across repeated retry windows", async () => {
    const storage = installPersistentStorage();
    const clock = vi.spyOn(Date, "now").mockReturnValue(1_000_000_000_000);
    vi.resetModules();
    const fresh = await import("./general-chat-signout");
    const userId = nextUserId++;
    const owner = createOwner();
    fresh.activateGeneralChatSession(owner, userId);
    for (let index = 0; index < 4; index += 1) {
      const failed = fresh.beginGeneralChatSignOut(owner, userId)!;
      fresh.finishGeneralChatSignOut(createOwner(), failed, false);
      const retry = fresh.beginGeneralChatSignOut(createOwner(), userId)!;
      expect(retry.retryOf).toBe(failed.eventId);
      fresh.finishGeneralChatSignOut(createOwner(), retry, true);
      clock.mockReturnValue(failed.startedAt! + 24 * 60 * 60 * 1000 + 1);
    }
    const prefix = `${fresh.generalChatSignOutChannel()}:replaced:${userId}:`;
    const keys = Array.from({ length: storage.length }, (_, index) => storage.key(index));
    expect(keys.filter(key => key?.startsWith(prefix))).toHaveLength(1);
  });

  it("retains an expired replacement when its old stored attempt cannot be removed", async () => {
    const storage = installPersistentStorage();
    const clock = vi.spyOn(Date, "now").mockReturnValue(1_000_000_000_000);
    vi.resetModules();
    const fresh = await import("./general-chat-signout");
    const userId = nextUserId++;
    const owner = createOwner();
    fresh.activateGeneralChatSession(owner, userId);
    const old = fresh.beginGeneralChatSignOut(owner, userId)!;
    fresh.finishGeneralChatSignOut(createOwner(), old, false);
    const oldKey = `${fresh.generalChatSignOutChannel()}:incomplete:${userId}:${old.eventId}`;
    const originalRemove = storage.removeItem;
    vi.spyOn(storage, "removeItem").mockImplementation((key) => {
      if (key === oldKey) throw new DOMException("denied", "SecurityError");
      originalRemove(key);
    });
    const retry = fresh.beginGeneralChatSignOut(owner, userId)!;
    fresh.finishGeneralChatSignOut(createOwner(), retry, true);
    clock.mockReturnValue(old.startedAt! + 24 * 60 * 60 * 1000 + 1);
    const next = fresh.beginGeneralChatSignOut(owner, userId)!;
    fresh.finishGeneralChatSignOut(createOwner(), next, false);
    fresh.beginGeneralChatSignOut(owner, userId);
    expect(storage.getItem(oldKey)).not.toBeNull();
    expect(storage.getItem(`${fresh.generalChatSignOutChannel()}:replaced:${userId}:${old.eventId}`)).not.toBeNull();
    expect(fresh.getIncompleteGeneralChatSignOut(userId)?.eventId).not.toBe(old.eventId);
  });

  it("publishes correlated pending and final outcomes without credentials", () => {
    const userId = nextUserId++;
    const sessionOwner = createOwner();
    activateGeneralChatSession(sessionOwner, userId);
    FakeBroadcastChannel.instances = [];

    const ticket = beginGeneralChatSignOut(sessionOwner, userId)!;
    const pendingChannel = FakeBroadcastChannel.instances.at(-1)!;
    const pending = pendingChannel.posted[0] as GeneralChatSignOutEvent;
    expect(pending).toMatchObject({ type: "account-signout", phase: "pending", userId, ...ticket });
    expect(JSON.stringify(pending)).not.toMatch(/token|credential|csrf|grant/i);
    expect(pendingChannel.closed).toBe(true);

    const operationOwner = createOwner();
    expect(finishGeneralChatSignOut(operationOwner, ticket, false)).toBe(true);
    const finalChannel = FakeBroadcastChannel.instances.at(-1)!;
    expect(finalChannel.posted[0]).toEqual({
      type: "account-signout",
      phase: "final",
      ...ticket,
      generalChatRevoked: false,
    });
    expect(getIncompleteGeneralChatSignOut(userId)).toMatchObject({ status: "incomplete", ...ticket });
  });

  it("delivers pending and final peer feedback through storage events when BroadcastChannel is unavailable", () => {
    vi.stubGlobal("BroadcastChannel", undefined);
    const userId = nextUserId++;
    const owner = createOwner();
    const sessionEpoch = activateGeneralChatSession(owner, userId);
    const listener = vi.fn<(event: GeneralChatSignOutEvent) => void>();
    const unsubscribe = subscribeGeneralChatSignOut(listener, owner, userId);

    const pending: GeneralChatSignOutEvent = {
      type: "account-signout",
      phase: "pending",
      userId,
      sessionEpoch,
      eventId: "pending-storage-event",
    };
    dispatchStorageEvent(pending);
    const final: GeneralChatSignOutEvent = {
      type: "account-signout",
      phase: "final",
      userId,
      sessionEpoch,
      eventId: pending.eventId,
      generalChatRevoked: false,
    };
    dispatchStorageEvent(final);
    dispatchStorageEvent(final);
    dispatchStorageEvent(pending);

    expect(listener.mock.calls.map(([event]) => event.phase)).toEqual(["pending", "final"]);
    expect(isGeneralChatSignedOut(owner, userId)).toBe(true);
    expect(getIncompleteGeneralChatSignOut(userId)).toMatchObject({ status: "incomplete", eventId: final.eventId });
    unsubscribe();
  });

  it("keeps live same-account peers in the current epoch and rejects delayed older-session events", () => {
    const userId = nextUserId++;
    const tabA1Owner = createOwner();
    const tabA2Owner = createOwner();
    const epochA1 = activateGeneralChatSession(tabA1Owner, userId);
    const oldTicket = beginGeneralChatSignOut(tabA1Owner, userId)!;
    const earlierLiveTab = createOwner();
    const blockedPeer = createOwner();
    bindGeneralChatSession(earlierLiveTab, userId);
    bindGeneralChatSession(blockedPeer, userId);
    rememberGeneralChatSignOut(blockedPeer, userId, epochA1);
    const peerEvents = vi.fn<(event: GeneralChatSignOutEvent) => void>();
    const unsubscribePeer = subscribeGeneralChatSignOut(peerEvents, earlierLiveTab, userId);

    const epochA2 = activateGeneralChatSession(tabA2Owner, userId);
    expect(epochA2).not.toBe(epochA1);
    expect(bindGeneralChatSession(earlierLiveTab, userId)).toBe(epochA2);
    expect(peerEvents).toHaveBeenCalledWith(expect.objectContaining({ phase: "session-started", sessionEpoch: epochA2 }));
    expect(isGeneralChatSignedOut(blockedPeer, userId)).toBe(true);
    expect(isGeneralChatSignedOut(tabA2Owner, userId)).toBe(false);

    const listener = vi.fn<(event: GeneralChatSignOutEvent) => void>();
    const unsubscribe = subscribeGeneralChatSignOut(listener, tabA2Owner, userId);
    dispatchStorageEvent({
      type: "account-signout",
      phase: "pending",
      userId,
      sessionEpoch: epochA1,
      eventId: "old-session-event",
    });
    expect(listener).not.toHaveBeenCalled();
    expect(finishGeneralChatSignOut(tabA2Owner, oldTicket, false)).toBe(false);
    expect(isGeneralChatSignedOut(tabA2Owner, userId)).toBe(false);
    expect(getIncompleteGeneralChatSignOut(userId)).toBeNull();

    const ticketA2 = beginGeneralChatSignOut(tabA2Owner, userId)!;
    expect(isGeneralChatSignedOut(earlierLiveTab, userId)).toBe(true);
    expect(ticketA2.sessionEpoch).toBe(epochA2);
    unsubscribe();
    unsubscribePeer();
  });

  it("does not coalesce separate owners and leaves an incomplete marker through failed re-authentication", () => {
    const userId = nextUserId++;
    const originalOwner = createOwner();
    activateGeneralChatSession(originalOwner, userId);
    const first = beginGeneralChatSignOut(originalOwner, userId)!;
    const secondOwner = createOwner();
    const second = beginGeneralChatSignOut(secondOwner, userId)!;
    expect(first.eventId).not.toBe(second.eventId);

    const operationOwner = createOwner();
    expect(finishGeneralChatSignOut(operationOwner, second, false)).toBe(true);
    const failedLoginOwner = createOwner();
    expect(bindGeneralChatSession(failedLoginOwner, userId)).toBe(second.sessionEpoch);
    expect(isGeneralChatSignedOut(failedLoginOwner, userId)).toBe(true);
    expect(getIncompleteGeneralChatSignOut(userId)).toMatchObject({ status: "incomplete", eventId: second.eventId });
  });

  it("never confirms an older ticket over another tab's pending or failed attempt", () => {
    for (const failed of [false, true]) {
      const userId = nextUserId++;
      const firstOwner = createOwner();
      activateGeneralChatSession(firstOwner, userId);
      const events: GeneralChatSignOutEvent[] = [];
      const unsubscribe = subscribeGeneralChatSignOut(event => events.push(event), createOwner(), userId);
      try {
        const first = beginGeneralChatSignOut(firstOwner, userId)!;
        const second = beginGeneralChatSignOut(createOwner(), userId)!;
        if (failed) finishGeneralChatSignOut(createOwner(), second, false);
        finishGeneralChatSignOut(createOwner(), first, true);
        // Reversing channel delivery must not mask the second operation.
        dispatchStorageEvent({ type: "account-signout", phase: "final", ...first, generalChatRevoked: true });
        expect(getIncompleteGeneralChatSignOut(userId)).toMatchObject({
          eventId: second.eventId, status: failed ? "incomplete" : "pending",
        });
        expect(events.some(event => event.phase === "final" && event.generalChatRevoked)).toBe(false);
        if (!failed) finishGeneralChatSignOut(createOwner(), second, false);
        const retry = beginGeneralChatSignOut(createOwner(), userId)!;
        expect(finishGeneralChatSignOut(createOwner(), retry, true)).toBe(true);
        expect(getIncompleteGeneralChatSignOut(userId)).toBeNull();
        expect(events.at(-1)).toMatchObject({ phase: "final", generalChatRevoked: true, eventId: retry.eventId });
      } finally {
        unsubscribe();
      }
    }
  });

  it("recovers an unconfirmed sign-out after reload even past 2,000 unrelated storage keys", async () => {
    const storage = installPersistentStorage();
    const userId = nextUserId++;
    const owner = createOwner();
    activateGeneralChatSession(owner, userId);
    for (let i = 0; i < 2_001; i += 1) storage.setItem(`unrelated-${i}`, "x");
    expect(storage.length).toBeGreaterThan(2_000);
    const ticket = beginGeneralChatSignOut(owner, userId)!;
    expect(finishGeneralChatSignOut(createOwner(), ticket, false)).toBe(true);

    vi.resetModules();
    const fresh = await import("./general-chat-signout");
    expect(fresh.isGeneralChatSignedOut(createOwner(), userId)).toBe(true);
    expect(fresh.getIncompleteGeneralChatSignOut()).toMatchObject({
      userId, eventId: ticket.eventId, status: "incomplete",
    });
    expect(fresh.isGeneralChatSignedOut(createOwner(), nextUserId++)).toBe(false);
    const retry = fresh.beginGeneralChatSignOut(createOwner(), userId)!;
    expect(retry.retryOf).toBe(ticket.eventId);
    expect(fresh.finishGeneralChatSignOut(createOwner(), retry, true)).toBe(true);
    expect(fresh.getIncompleteGeneralChatSignOut(userId)).toBeNull();
  });

  it("ignores the old result when a retry wins before a delayed sign-out failure", async () => {
    installPersistentStorage();
    const userId = nextUserId++;
    const owner = createOwner();
    activateGeneralChatSession(owner, userId);
    const initialTime = Date.now();
    const clock = vi.spyOn(Date, "now").mockReturnValue(initialTime);
    const first = beginGeneralChatSignOut(owner, userId)!;
    clock.mockReturnValue(initialTime + 15_001);
    const retry = beginGeneralChatSignOut(createOwner(), userId)!;
    expect(retry.retryOf).toBe(first.eventId);
    expect(finishGeneralChatSignOut(createOwner(), retry, true)).toBe(true);
    clock.mockRestore();

    vi.resetModules();
    const fresh = await import("./general-chat-signout");
    const seen = vi.fn();
    const stop = fresh.subscribeGeneralChatSignOut(seen, createOwner(), userId);
    try {
      dispatchStorageEvent({ ...first, type: "account-signout", phase: "final", generalChatRevoked: false });
      FakeBroadcastChannel.instances.at(-1)!.emit({ ...first, type: "account-signout", phase: "pending" });
      expect(seen).not.toHaveBeenCalled();
      expect(finishGeneralChatSignOut(createOwner(), first, false)).toBe(false);
      expect(fresh.getIncompleteGeneralChatSignOut(userId)).toBeNull();

      const independent = fresh.beginGeneralChatSignOut(createOwner(), userId)!;
      expect(fresh.finishGeneralChatSignOut(createOwner(), independent, false)).toBe(true);
      dispatchStorageEvent({ ...first, type: "account-signout", phase: "final", generalChatRevoked: true });
      expect(fresh.getIncompleteGeneralChatSignOut(userId)).toMatchObject({
        status: "incomplete", eventId: independent.eventId,
      });
    } finally {
      stop();
    }
  });

  it("does not re-open a settled ticket on a newly mounted route", () => {
    const userId = nextUserId++;
    const owner = createOwner();
    activateGeneralChatSession(owner, userId);
    const original = subscribeGeneralChatSignOut(vi.fn(), owner, userId);
    const ticket = beginGeneralChatSignOut(owner, userId)!;
    try {
      expect(finishGeneralChatSignOut(createOwner(), ticket, true)).toBe(true);
    } finally {
      original();
    }
    const onRemount = vi.fn();
    const stop = subscribeGeneralChatSignOut(onRemount, createOwner(), userId);
    try {
      dispatchStorageEvent({ ...ticket, type: "account-signout", phase: "pending" });
      dispatchStorageEvent({ ...ticket, type: "account-signout", phase: "final", generalChatRevoked: true });
      expect(getIncompleteGeneralChatSignOut(userId)).toBeNull();
      expect(onRemount).not.toHaveBeenCalled();
    } finally {
      stop();
    }
  });

  it("keeps a new login current when the previous epoch is readable but writes are denied", () => {
    installPersistentStorage();
    const userId = nextUserId++;
    const earlier = createOwner();
    activateGeneralChatSession(earlier, userId);
    const delayed = beginGeneralChatSignOut(earlier, userId)!;
    vi.spyOn(localStorage, "setItem").mockImplementation(() => {
      throw new DOMException("write denied", "QuotaExceededError");
    });
    const next = createOwner();
    const epoch = activateGeneralChatSession(next, userId);
    expect(epoch).not.toBe(delayed.sessionEpoch);
    expect(bindGeneralChatSession(next, userId)).toBe(epoch);
    expect(finishGeneralChatSignOut(createOwner(), delayed, false)).toBe(false);
    expect(isGeneralChatSignedOut(next, userId)).toBe(false);
    expect(getIncompleteGeneralChatSignOut(userId)).toBeNull();
  });

  it("delivers between separate tabs through BroadcastChannel when storage is denied", async () => {
    const denied = () => { throw new DOMException("Storage blocked", "SecurityError"); };
    vi.spyOn(localStorage, "getItem").mockImplementation(denied);
    vi.spyOn(localStorage, "setItem").mockImplementation(denied);
    const userId = nextUserId++;
    const owner = createOwner();
    const firstEpoch = bindGeneralChatSession(owner, userId);
    const received: GeneralChatSignOutEvent[] = [];
    const stop = subscribeGeneralChatSignOut(event => received.push(event), owner, userId);
    const listener = FakeBroadcastChannel.instances.at(-1)!;
    try {
      // Use a second module instance to model a second tab's independent memory.
      vi.resetModules();
      const remote = await import("./general-chat-signout");
      const peer = createOwner();
      expect(remote.bindGeneralChatSession(peer, userId)).not.toBe(firstEpoch);
      const ticket = remote.beginGeneralChatSignOut(peer, userId)!;
      const pending = FakeBroadcastChannel.instances.at(-1)!.posted[0];
      listener.emit(pending);
      expect(isGeneralChatSignedOut(owner, userId)).toBe(true);
      remote.finishGeneralChatSignOut(createOwner(), ticket, false);
      const final = FakeBroadcastChannel.instances.at(-1)!.posted[0];
      listener.emit(final);
      listener.emit(pending);
      expect(received.map(event => event.phase)).toEqual(["pending", "final"]);
      expect(getIncompleteGeneralChatSignOut(userId)).toMatchObject({ eventId: ticket.eventId, status: "incomplete" });

      const replacement = createOwner();
      activateGeneralChatSession(replacement, userId);
      const fresh = subscribeGeneralChatSignOut(vi.fn(), replacement, userId);
      try {
        const newChannel = FakeBroadcastChannel.instances.at(-1)!;
        newChannel.emit(pending);
        newChannel.emit(final);
        expect(isGeneralChatSignedOut(replacement, userId)).toBe(false);
      } finally {
        fresh();
      }
    } finally {
      stop();
    }
  });

  it("does not deliver a late final outcome after the logout owner is replaced", () => {
    const userId = nextUserId++;
    const sessionOwner = createOwner();
    activateGeneralChatSession(sessionOwner, userId);
    const ticket = beginGeneralChatSignOut(sessionOwner, userId)!;
    const operationController = new AbortController();
    const operationOwner: AuthOwner = { id: nextOwnerId++, signal: operationController.signal };
    const received: GeneralChatSignOutEvent[] = [];
    const unsubscribe = subscribeGeneralChatSignOut((event) => received.push(event));

    operationController.abort();
    const newOwner = createOwner();
    activateGeneralChatSession(newOwner, userId);
    expect(finishGeneralChatSignOut(operationOwner, ticket, false)).toBe(false);
    expect(received.filter((event) => event.phase === "final")).toHaveLength(0);
    expect(isGeneralChatSignedOut(newOwner, userId)).toBe(false);
    expect(getIncompleteGeneralChatSignOut(userId)).toBeNull();
    unsubscribe();
  });

  it("keeps both phases when reads are blocked and the same ticket arrives twice", () => {
    const userId = nextUserId++;
    const owner = createOwner();
    const denied = () => { throw new DOMException("blocked", "SecurityError"); };
    vi.stubGlobal("localStorage", {
      getItem: denied,
      setItem: denied,
      removeItem: denied,
      key: denied,
      get length() { return denied(); },
      clear: vi.fn(),
    });
    const epoch = activateGeneralChatSession(owner, userId);
    const listener = vi.fn<(event: GeneralChatSignOutEvent) => void>();
    const unsubscribe = subscribeGeneralChatSignOut(listener, owner, userId);
    try {
      const ticket = beginGeneralChatSignOut(owner, userId)!;
      expect(ticket.sessionEpoch).toBe(epoch);
      expect(getIncompleteGeneralChatSignOut(userId)?.status).toBe("pending");
      expect(finishGeneralChatSignOut(createOwner(), ticket, true)).toBe(true);
      dispatchStorageEvent({ ...ticket, type: "account-signout", phase: "pending" });
      expect(listener.mock.calls.map(([event]) => event.phase)).toEqual(["pending", "final"]);
      expect(isGeneralChatSignedOut(owner, userId)).toBe(true);
      expect(getIncompleteGeneralChatSignOut(userId)).toBeNull();
      expect(() => getIncompleteGeneralChatSignOut()).not.toThrow();
    } finally {
      unsubscribe();
    }
  });

  it("keeps peer notices separate from the sender even if the browser echoes both phases", () => {
    const userId = nextUserId++;
    const owner = createOwner();
    const sessionEpoch = activateGeneralChatSession(owner, userId);
    const notices = vi.fn();
    const unsubscribe = subscribeGeneralChatSignOut(notices, undefined, undefined, "peers");
    try {
      const ticket = beginGeneralChatSignOut(owner, userId)!;
      finishGeneralChatSignOut(createOwner(), ticket, true);
      dispatchStorageEvent({ ...ticket, type: "account-signout", phase: "pending" });
      dispatchStorageEvent({ ...ticket, type: "account-signout", phase: "final", generalChatRevoked: true });
      expect(notices).not.toHaveBeenCalled();
      dispatchStorageEvent({ type: "account-signout", userId, sessionEpoch, eventId: "other-tab", phase: "pending" });
      expect(notices).toHaveBeenCalledOnce();
    } finally {
      unsubscribe();
    }
  });

  it("normalizes deployment paths used in channel names", () => {
    expect(generalChatSignOutChannel("/meridian/")).toBe(generalChatSignOutChannel("/meridian"));
    expect(generalChatSignOutChannel("/meridian")).not.toBe(generalChatSignOutChannel("/other"));
    expect(generalChatSignOutChannel("/meridian")).not.toBe(generalChatSignOutChannel("/"));
  });
});
