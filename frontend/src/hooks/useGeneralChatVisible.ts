import { useEffect, useState } from "react";
import { apiClient } from "@/lib/api/core";
import { useAuthStore } from "@/stores/useAuthStore";

export function useGeneralChatVisible() {
  const userId = useAuthStore((state) => state.user?.id);
  const [visibleFor, setVisibleFor] = useState<typeof userId>(undefined);
  useEffect(() => {
    const controller = new AbortController();
    setVisibleFor(undefined);
    if (userId == null) return () => controller.abort();
    let checking = false;
    async function refresh() {
      if (checking || document.visibilityState === "hidden") return;
      checking = true;
      try {
        const { data } = await apiClient.get("/general-chat/capabilities", {
          signal: controller.signal, params: { discovery: true },
        });
        if (!controller.signal.aborted) {
          setVisibleFor(data?.enabled === true && data?.embedded === true ? userId : undefined);
        }
      } catch {
        // Keep a known entry available for retry during a transient outage.
      } finally {
        checking = false;
      }
    }
    void refresh();
    const timer = window.setInterval(refresh, 30_000);
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [userId]);
  return userId != null && visibleFor === userId;
}
