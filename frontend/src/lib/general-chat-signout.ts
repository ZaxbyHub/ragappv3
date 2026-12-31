import type { AuthOwner } from "./api/auth-lifecycle";
import { APP_BASENAME, normalizeBasePath } from "./paths";

export function generalChatSignOutChannel(base = APP_BASENAME): string {
  return "meridian-general-chat-signout:" + (normalizeBasePath(base) || "/");
}

// Another tab might still have an unexpired access token. Never mint a
// replacement grant for that owner on Retry or after navigating away and back.
// Interactive sign-in replaces the owner. No credential goes into storage.
const signedOutAccounts = new WeakMap<AuthOwner, number>();

export function rememberGeneralChatSignOut(owner: AuthOwner, userId: number): void {
  signedOutAccounts.set(owner, userId);
}

export function isGeneralChatSignedOut(owner: AuthOwner, userId: number): boolean {
  return signedOutAccounts.get(owner) === userId;
}

interface GeneralChatSignOutMessage {
  type: "account-signout";
  userId: number;
}

function isGeneralChatSignOutMessage(value: unknown): value is GeneralChatSignOutMessage {
  if (!value || typeof value !== "object") return false;
  const candidate = value as Partial<GeneralChatSignOutMessage>;
  return candidate.type === "account-signout"
    && typeof candidate.userId === "number"
    && Number.isSafeInteger(candidate.userId)
    && candidate.userId > 0;
}

/**
 * Notify same-origin tabs that an account is signing out so its embedded
 * General Chat grant is removed immediately. The message carries only the
 * numeric account id needed to preserve other accounts; it never carries an
 * access token, refresh credential, CSRF token, or chat grant.
 */
export function publishGeneralChatSignOut(userId: number): void {
  if (!Number.isSafeInteger(userId) || userId <= 0 || typeof BroadcastChannel === "undefined") return;

  let channel: BroadcastChannel | undefined;
  try {
    channel = new BroadcastChannel(generalChatSignOutChannel());
    channel.postMessage({ type: "account-signout", userId } satisfies GeneralChatSignOutMessage);
  } catch {
    // Cross-tab notification is best effort. It must never prevent this tab's
    // local sign-out or make auth transport wait on browser channel support.
  } finally {
    try {
      channel?.close();
    } catch {
      // A broken browser channel must not interrupt the logout action.
    }
  }
}

/** Subscribe to account sign-outs from other same-origin tabs. */
export function subscribeGeneralChatSignOut(listener: (userId: number) => void): () => void {
  if (typeof BroadcastChannel === "undefined") return () => undefined;

  let channel: BroadcastChannel;
  try {
    channel = new BroadcastChannel(generalChatSignOutChannel());
  } catch {
    return () => undefined;
  }

  const handleMessage = (event: MessageEvent<unknown>) => {
    if (isGeneralChatSignOutMessage(event.data)) listener(event.data.userId);
  };
  channel.addEventListener("message", handleMessage);
  return () => {
    channel.removeEventListener("message", handleMessage);
    channel.close();
  };
}
