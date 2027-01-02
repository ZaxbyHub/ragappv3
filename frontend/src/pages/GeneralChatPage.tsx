import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { GeneralChat } from "@/general/GeneralChat";
import { createGeneralChatClient } from "@/general/api";
import type { GeneralChatClient } from "@/general/types";
import { apiClient } from "@/lib/api/core";
import { appPath } from "@/lib/paths";
import { captureAuthOwner, isCurrentAuthOwner } from "@/lib/api/auth-lifecycle";
import {
  bindGeneralChatSession,
  getIncompleteGeneralChatSignOut,
  isGeneralChatSignedOut,
  subscribeGeneralChatSignOut,
} from "@/lib/general-chat-signout";
import { useAuthStore } from "@/stores/useAuthStore";

function GeneralChatSession({ userId }: { userId: number | undefined }) {
  const [attempt, setAttempt] = useState(0);
  const [client, setClient] = useState<GeneralChatClient | null>(null);
  const [status, setStatus] = useState<"loading" | "unavailable" | "ready" | "signout-pending" | "signout-incomplete" | "signed-out">("loading");
  const messageRef = useRef<HTMLDivElement>(null);
  const navigate = useNavigate();

  useEffect(() => {
    if (status === "signout-pending" || status === "signout-incomplete" || status === "signed-out") {
      messageRef.current?.focus();
    }
  }, [status]);

  useEffect(() => {
    if (status !== "signout-pending") return;
    // The tab performing sign-out might close before sending the outcome.
    // Never assume success or leave the recipient waiting indefinitely.
    const timer = window.setTimeout(() => {
      setStatus((value) => value === "signout-pending" ? "signout-incomplete" : value);
    }, 15_000);
    return () => window.clearTimeout(timer);
  }, [status]);

  useEffect(() => {
    const controller = new AbortController();
    const owner = captureAuthOwner();
    if (userId === undefined) {
      setClient(null);
      setStatus("signed-out");
      return;
    }
    const lostOwner = () => {
      controller.abort();
      setClient(null);
      const incomplete = getIncompleteGeneralChatSignOut(userId);
      setStatus(isGeneralChatSignedOut(owner, userId)
        ? incomplete?.status === "pending" ? "signout-pending" : incomplete ? "signout-incomplete" : "signed-out"
        : "unavailable");
    };
    const unsubscribeSignOut = subscribeGeneralChatSignOut((event) => {
      if (event.userId !== userId || !isCurrentAuthOwner(owner)) return;
      if (event.phase === "session-started") {
        bindGeneralChatSession(owner, userId);
        return;
      }
      controller.abort();
      setClient(null);
      if (event.phase === "pending") setStatus("signout-pending");
      else setStatus(event.generalChatRevoked ? "signed-out" : "signout-incomplete");
    }, owner, userId);
    owner.signal.addEventListener("abort", lostOwner, { once: true });
    const current = () => !controller.signal.aborted && isCurrentAuthOwner(owner) && !isGeneralChatSignedOut(owner, userId);
    async function launch() {
      try {
        const { data: capability } = await apiClient.get("/general-chat/capabilities", { signal: controller.signal });
        if (!current()) return;
        if (capability?.enabled !== true || capability?.embedded !== true || capability?.ready !== true) throw new Error("Unavailable");
        const { data } = await apiClient.post("/general-chat/launch", undefined, { signal: controller.signal });
        if (!current()) return;
        if (typeof data?.token !== "string" || !data.token || data.origin !== "") throw new Error("Invalid grant");
        setClient(createGeneralChatClient(data.token, appPath("/api/general")));
        setStatus("ready");
      } catch {
        if (current()) setStatus("unavailable");
      }
    }
    if (isGeneralChatSignedOut(owner, userId)) {
      // A tab can navigate here between the pending and final events.
      // Keep listening for the outcome without attempting to launch chat.
      lostOwner();
    } else {
      setClient(null);
      setStatus("loading");
      void launch();
    }
    return () => {
      unsubscribeSignOut();
      owner.signal.removeEventListener("abort", lostOwner);
      controller.abort();
    };
  }, [attempt, userId]);

  async function openLogin(retry = false) {
    const session = useAuthStore.getState();
    if (session.user && session.user.id !== userId) return;
    if (retry || session.isAuthenticated) {
      const signOut = session.logout();
      const owner = captureAuthOwner();
      try {
        await signOut;
      } catch {
        // The Login page keeps the incomplete outcome visible if retry fails.
      }
      if (!isCurrentAuthOwner(owner)) return;
    }
    // The in-app router already applies the deployment basename.
    navigate("/login", { replace: true });
  }

  if (status === "ready" && client) return <GeneralChat api={client} embedded onReopen={() => setAttempt((value) => value + 1)} />;
  if (status === "loading") return <div role="status">Loading General Chat…</div>;
  if (status === "signout-pending" || status === "signed-out" || status === "signout-incomplete") {
    const pending = status === "signout-pending";
    const retry = status === "signout-incomplete";
    const message = pending
      ? "Signing out General Chat…"
      : retry
        ? "General Chat sign-out could not be confirmed. Existing sessions may still be active."
        : "General Chat was signed out. Sign in again to reopen it.";
    return (
      <div
        ref={messageRef}
        role={pending ? "status" : "alert"}
        tabIndex={-1}
        className="flex h-full flex-col overflow-y-auto p-6 text-center"
      >
        <div className="m-auto flex max-w-md flex-col items-center gap-4">
          <p>{message}</p>
          {!pending && (
            <Button type="button" onClick={() => void openLogin(retry)}>
              {retry ? "Retry sign-out" : "Sign in again"}
            </Button>
          )}
        </div>
      </div>
    );
  }
  return <div role="alert"><p>General Chat is unavailable.</p><button type="button" onClick={() => setAttempt((value) => value + 1)}>Retry</button></div>;
}

export default function GeneralChatPage() {
  const userId = useAuthStore((state) => state.user?.id);
  return <GeneralChatSession key={userId ?? "anonymous"} userId={userId} />;
}
