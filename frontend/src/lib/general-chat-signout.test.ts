import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { generalChatSignOutChannel, publishGeneralChatSignOut, subscribeGeneralChatSignOut } from "./general-chat-signout";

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

describe("General Chat cross-tab sign-out messages", () => {
  beforeEach(() => {
    FakeBroadcastChannel.instances = [];
    vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);
  });

  afterEach(() => vi.unstubAllGlobals());

  it("broadcasts only the account id needed to clear matching tabs", () => {
    publishGeneralChatSignOut(7);

    const channel = FakeBroadcastChannel.instances[0]!;
    expect(channel.name).toBe(generalChatSignOutChannel());
    expect(channel.posted).toEqual([{ type: "account-signout", userId: 7 }]);
    expect(channel.closed).toBe(true);
  });

  it("separates deployments even when two accounts have the same id", () => {
    expect(generalChatSignOutChannel("/meridian/")).toBe(generalChatSignOutChannel("/meridian"));
    expect(generalChatSignOutChannel("/meridian")).not.toBe(generalChatSignOutChannel("/other"));
    expect(generalChatSignOutChannel("/meridian")).not.toBe(generalChatSignOutChannel("/"));
  });

  it("accepts only valid account sign-out messages and closes on unsubscribe", () => {
    const listener = vi.fn();
    const unsubscribe = subscribeGeneralChatSignOut(listener);
    const channel = FakeBroadcastChannel.instances[0]!;

    channel.emit({ type: "account-signout", userId: 7 });
    channel.emit({ type: "account-signout", userId: "7" });
    channel.emit({ type: "other", userId: 8 });
    expect(listener).toHaveBeenCalledTimes(1);
    expect(listener).toHaveBeenCalledWith(7);

    unsubscribe();
    expect(channel.closed).toBe(true);
    channel.emit({ type: "account-signout", userId: 8 });
    expect(listener).toHaveBeenCalledTimes(1);
    expect(listener).toHaveBeenCalledWith(7);
  });
});
