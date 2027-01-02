import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import GeneralChatPage from "@/pages/GeneralChatPage";
import type { AuthOwner } from "@/lib/api/auth-lifecycle";
import {
  activateGeneralChatSession,
  bindGeneralChatSession,
  generalChatSignOutChannel,
  type GeneralChatSignOutEvent,
} from "@/lib/general-chat-signout";
import type { GeneralChatClient, GeneralMessage, GeneralThread } from "@/general/types";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  userId: 731_241,
  owner: new AbortController(),
  chatClient: null as GeneralChatClient | null,
}));

vi.mock("@/lib/api/core", () => ({ apiClient: { get: mocks.get, post: mocks.post } }));
vi.mock("@/lib/api/auth-lifecycle", () => ({
  captureAuthOwner: () => mocks.owner as unknown as AuthOwner,
  isCurrentAuthOwner: (owner: AuthOwner) => !owner.signal.aborted,
}));
vi.mock("@/general/api", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/general/api")>(),
  createGeneralChatClient: () => mocks.chatClient,
}));
vi.mock("@/stores/useAuthStore", () => ({
  useAuthStore: (selector: (state: unknown) => unknown) => selector({ user: { id: mocks.userId } }),
}));

class PeerBroadcastChannel extends EventTarget {
  static readonly open = new Set<PeerBroadcastChannel>();
  readonly name: string;

  constructor(name: string) {
    super();
    this.name = name;
    PeerBroadcastChannel.open.add(this);
  }

  postMessage(data: unknown) {
    for (const channel of PeerBroadcastChannel.open) {
      if (channel !== this && channel.name === this.name) {
        channel.dispatchEvent(new MessageEvent("message", { data }));
      }
    }
  }

  close() {
    PeerBroadcastChannel.open.delete(this);
  }
}

function makeThread(): GeneralThread {
  return { id: "peer-signout-thread", title: "Saved thread", mode: "auto", updated_at: 1_800_000_000 };
}

function makeClient(turn: GeneralChatClient["turn"], savedAnswer: GeneralMessage): GeneralChatClient {
  const thread = makeThread();
  return {
    setViewActive: vi.fn(),
    getConfig: vi.fn().mockResolvedValue({ models: ["local-llama"], web_available: true }),
    listThreads: vi.fn().mockResolvedValue([thread]),
    createThread: vi.fn().mockResolvedValue(thread),
    getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [savedAnswer] }),
    deleteThread: vi.fn().mockResolvedValue(undefined),
    uploadFile: vi.fn().mockResolvedValue({ id: 7, name: "notes.txt" }),
    deleteFile: vi.fn().mockResolvedValue(undefined),
    plan: vi.fn().mockResolvedValue({ plan: "Compare the current sources." }),
    turn,
  };
}

function peerEvent(
  phase: "pending" | "final",
  userId: number,
  sessionEpoch: string,
  eventId: string,
  generalChatRevoked = false,
): GeneralChatSignOutEvent {
  if (phase === "pending") {
    return { type: "account-signout", phase, userId, sessionEpoch, eventId };
  }
  return { type: "account-signout", phase, userId, sessionEpoch, eventId, generalChatRevoked };
}

describe("embedded General Chat peer sign-out", () => {
  beforeEach(() => {
    localStorage.clear();
    mocks.get.mockReset().mockResolvedValue({ data: { enabled: true, embedded: true, ready: true } });
    mocks.post.mockReset().mockResolvedValue({ data: { token: "test-grant", origin: "" } });
    mocks.userId = 731_241;
    mocks.owner = new AbortController();
    mocks.chatClient = null;
  });

  it("aborts an embedded turn on a matching peer sign-out and keeps failed-revocation recovery", async () => {
    vi.stubGlobal("BroadcastChannel", PeerBroadcastChannel);

    const savedAnswer: GeneralMessage = {
      id: 42,
      role: "assistant",
      content: "Saved incomplete answer",
      sources: [],
      queries: [],
      incomplete: true,
      continue_available: true,
    };
    let releaseTurn!: () => void;
    const suspendedTurn = new Promise<void>((resolve) => { releaseTurn = resolve; });
    const turn = vi.fn<GeneralChatClient["turn"]>().mockImplementation(async (_id, _input, _signal, emit) => {
      emit({ type: "delta", text: "Uncommitted partial output" });
      await suspendedTurn;
      emit({ type: "delta", text: "Late delta after sign-out" });
      emit({ type: "error", text: "Late stream failure" });
    });
    mocks.chatClient = makeClient(turn, savedAnswer);

    let page: ReturnType<typeof render> | undefined;
    let peer: PeerBroadcastChannel | undefined;
    let otherUserId: number | undefined;
    try {
      page = render(<MemoryRouter><GeneralChatPage /></MemoryRouter>);
      expect(await screen.findByText("Saved incomplete answer")).toBeTruthy();
      expect(await screen.findByRole("button", { name: "Continue" })).toBeTruthy();

      const composer = screen.getByLabelText("Message General Chat");
      fireEvent.change(composer, { target: { value: "Ask one more question" } });
      fireEvent.click(screen.getByRole("button", { name: "Send message" }));
      expect(await screen.findByText("Uncommitted partial output")).toBeTruthy();
      const turnSignal = turn.mock.calls[0]?.[2];
      expect(turnSignal).toBeDefined();
      expect(turnSignal?.aborted).toBe(false);

      peer = new PeerBroadcastChannel(generalChatSignOutChannel());

      const otherOwner = new AbortController();
      otherUserId = mocks.userId + 1;
      const otherEpoch = bindGeneralChatSession(otherOwner as unknown as AuthOwner, otherUserId);
      act(() => peer?.postMessage(peerEvent("final", otherUserId, otherEpoch, "other-user-final-01", true)));
      expect(turnSignal?.aborted).toBe(false);
      expect(screen.getByText("Uncommitted partial output")).toBeTruthy();
      otherOwner.abort();

      const owner = mocks.owner as unknown as AuthOwner;
      const sessionEpoch = bindGeneralChatSession(owner, mocks.userId);
      act(() => peer?.postMessage(peerEvent("pending", mocks.userId, sessionEpoch, "peer-signout-current-01")));
      expect(await screen.findByText("Signing out General Chat…")).toBeTruthy();
      expect(turnSignal?.aborted).toBe(true);
      expect(mocks.chatClient.setViewActive).toHaveBeenLastCalledWith(false);
      const readsAtSignOut = vi.mocked(mocks.chatClient.getThread).mock.calls.length;
      expect(screen.queryByText("Saved incomplete answer")).toBeNull();
      expect(screen.queryByText("Uncommitted partial output")).toBeNull();
      expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();

      act(() => peer?.postMessage(peerEvent("final", mocks.userId, sessionEpoch, "peer-signout-current-01")));
      expect(await screen.findByRole("button", { name: "Retry sign-out" })).toBeTruthy();

      await act(async () => {
        releaseTurn();
        await turn.mock.results[0]?.value;
      });
      expect(turn).toHaveBeenCalledTimes(1);
      expect(mocks.chatClient.getThread).toHaveBeenCalledTimes(readsAtSignOut);
      expect(turnSignal?.aborted).toBe(true);
      expect(screen.getByRole("button", { name: "Retry sign-out" })).toBeTruthy();
      expect(screen.queryByText("Saved incomplete answer")).toBeNull();
      expect(screen.queryByText("Uncommitted partial output")).toBeNull();
      expect(screen.queryByText("Late delta after sign-out")).toBeNull();
      expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    } finally {
      page?.unmount();
      releaseTurn();
      const pendingTurn = turn.mock.results[0]?.value;
      if (pendingTurn) await pendingTurn.catch(() => undefined);
      peer?.close();
      mocks.owner.abort();
      const cleanupOwner = new AbortController();
      activateGeneralChatSession(cleanupOwner as unknown as AuthOwner, mocks.userId);
      cleanupOwner.abort();
      if (otherUserId !== undefined) {
        const cleanupOtherOwner = new AbortController();
        activateGeneralChatSession(cleanupOtherOwner as unknown as AuthOwner, otherUserId);
        cleanupOtherOwner.abort();
      }
      mocks.owner = new AbortController();
      mocks.get.mockReset();
      mocks.post.mockReset();
      mocks.chatClient = null;
      localStorage.clear();
      PeerBroadcastChannel.open.clear();
      vi.unstubAllGlobals();
    }
  });
});
