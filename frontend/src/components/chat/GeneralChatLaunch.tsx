import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Globe } from "lucide-react";
import { Button } from "@/components/ui/button";
import { apiClient } from "@/lib/api/core";
import { captureAuthOwner, isCurrentAuthOwner, onAuthOwnerReplacement } from "@/lib/api/auth-lifecycle";
import { isGeneralChatSignedOut, subscribeGeneralChatSignOut } from "@/lib/general-chat-signout";
import { useAuthStore } from "@/stores/useAuthStore";

export function GeneralChatLaunch() {
  const userId = useAuthStore((state) => state.isLoading ? undefined : state.user?.id);
  const owner = useSyncExternalStore(onAuthOwnerReplacement, captureAuthOwner, captureAuthOwner);
  const [enabled, setEnabled] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [blocked, setBlocked] = useState(false);
  const requestRef = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setFailed(false);
    setBusy(false);
    setEnabled(false);
    if (userId === undefined || isGeneralChatSignedOut(owner, userId)) {
      setBlocked(true);
      return () => controller.abort();
    }
    setBlocked(false);

    const stopLaunch = () => {
      controller.abort();
      requestRef.current?.abort();
      setEnabled(false);
      setBlocked(true);
    };
    const unsubscribeSignOut = subscribeGeneralChatSignOut((event) => {
      if (event.userId !== userId || event.phase === "session-started") return;
      stopLaunch();
    }, owner, userId);
    owner.signal.addEventListener("abort", stopLaunch, { once: true });

    async function check() {
      try {
        const { data } = await apiClient.get("/general-chat/capabilities", { signal: controller.signal, params: { discovery: true } });
        if (userId !== undefined && !controller.signal.aborted && isCurrentAuthOwner(owner) && !isGeneralChatSignedOut(owner, userId)) {
          setEnabled(data?.enabled === true && data?.embedded !== true);
        }
      } catch {
        // Older or unavailable servers do not advertise this optional workspace.
      }
    }
    void check();
    return () => {
      unsubscribeSignOut();
      owner.signal.removeEventListener("abort", stopLaunch);
      controller.abort();
      if (requestRef.current) requestRef.current.abort();
    };
  }, [owner, userId]);

  async function openChat() {
    const currentUserId = useAuthStore.getState().user?.id;
    if (currentUserId === undefined || currentUserId !== userId || !isCurrentAuthOwner(owner) || isGeneralChatSignedOut(owner, currentUserId)) return;

    const controller = new AbortController();
    requestRef.current?.abort();
    requestRef.current = controller;
    setBusy(true);
    setFailed(false);
    try {
      const { data } = await apiClient.post("/general-chat/launch", undefined, { signal: controller.signal });
      if (controller.signal.aborted || !isCurrentAuthOwner(owner) || isGeneralChatSignedOut(owner, currentUserId)) return;
      const target = new URL(data.origin);
      if (target.protocol !== "https:" || target.hostname === location.hostname ||
          target.origin !== data.origin || !data.token) throw new Error("Invalid launch");
      target.pathname = "/";
      target.hash = new URLSearchParams({ token: data.token }).toString();
      // Avoid sending the current knowledge chat path or retaining an opener.
      const link = document.createElement("a");
      link.href = target.href;
      link.rel = "noreferrer noopener";
      link.referrerPolicy = "no-referrer";
      link.click();
    } catch {
      if (!controller.signal.aborted && isCurrentAuthOwner(owner) && !isGeneralChatSignedOut(owner, currentUserId)) setFailed(true);
    } finally {
      if (requestRef.current === controller) {
        requestRef.current = null;
        setBusy(false);
      }
    }
  }

  if (!enabled || blocked) return null;
  return (
    <Button variant="outline" size="sm" disabled={busy} onClick={openChat}
      aria-label={failed ? "Retry General Chat" : "General Chat"} title="General Chat">
      <Globe className="size-4" aria-hidden="true" />
      <span className={failed ? "" : "hidden lg:inline"}>{failed ? "Retry" : "General Chat"}</span>
    </Button>
  );
}
