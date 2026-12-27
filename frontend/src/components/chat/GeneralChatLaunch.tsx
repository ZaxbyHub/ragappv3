import { useEffect, useState } from "react";
import { Globe } from "lucide-react";
import { Button } from "@/components/ui/button";
import { apiClient } from "@/lib/api/core";

export function GeneralChatLaunch() {
  const [enabled, setEnabled] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    async function check() {
      try {
        const { data } = await apiClient.get("/general-chat/capabilities", { signal: controller.signal, params: { discovery: true } });
        if (!controller.signal.aborted) setEnabled(data?.enabled === true && data?.embedded !== true);
      } catch {
        // Older or unavailable servers do not advertise this optional workspace.
      }
    }
    void check();
    return () => controller.abort();
  }, []);

  async function openChat() {
    setBusy(true);
    setFailed(false);
    try {
      const { data } = await apiClient.post("/general-chat/launch");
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
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  if (!enabled) return null;
  return (
    <Button variant="outline" size="sm" disabled={busy} onClick={openChat}
      aria-label={failed ? "Retry General Chat" : "General Chat"} title="General Chat">
      <Globe className="size-4" aria-hidden="true" />
      <span className={failed ? "" : "hidden lg:inline"}>{failed ? "Retry" : "General Chat"}</span>
    </Button>
  );
}
