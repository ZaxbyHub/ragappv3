import { useEffect, useState } from "react";
import { GeneralChat } from "@/general/GeneralChat";
import { createGeneralChatClient } from "@/general/api";
import type { GeneralChatClient } from "@/general/types";
import { apiClient } from "@/lib/api/core";
import { captureAuthOwner, isCurrentAuthOwner } from "@/lib/api/auth-lifecycle";
import { appPath } from "@/lib/paths";
import { useAuthStore } from "@/stores/useAuthStore";

function GeneralChatSession() {
  const [attempt, setAttempt] = useState(0);
  const [client, setClient] = useState<GeneralChatClient | null>(null);
  const [status, setStatus] = useState<"loading" | "unavailable" | "ready">("loading");

  useEffect(() => {
    const controller = new AbortController();
    const owner = captureAuthOwner();
    const lostOwner = () => {
      controller.abort();
      setClient(null);
      setStatus("unavailable");
    };
    owner.signal.addEventListener("abort", lostOwner, { once: true });
    setClient(null);
    setStatus("loading");
    const current = () => !controller.signal.aborted && isCurrentAuthOwner(owner);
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
    void launch();
    return () => {
      owner.signal.removeEventListener("abort", lostOwner);
      controller.abort();
    };
  }, [attempt]);

  if (status === "ready" && client) return <GeneralChat api={client} embedded onReopen={() => setAttempt((value) => value + 1)} />;
  if (status === "loading") return <div role="status">Loading General Chat…</div>;
  return <div role="alert"><p>General Chat is unavailable.</p><button type="button" onClick={() => setAttempt((value) => value + 1)}>Retry</button></div>;
}

export default function GeneralChatPage() {
  const userId = useAuthStore((state) => state.user?.id);
  return <GeneralChatSession key={userId ?? "anonymous"} />;
}
