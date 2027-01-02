import { useEffect, useLayoutEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { toast } from "sonner";
import { captureAuthOwner, isCurrentAuthOwner } from "@/lib/api/auth-lifecycle";
import { bindGeneralChatSession, getIncompleteGeneralChatSignOut, rememberGeneralChatSignOut, subscribeGeneralChatSignOut, type GeneralChatSignOutEvent } from "@/lib/general-chat-signout";
import { useAuthStore } from "@/stores/useAuthStore";

/** Keep peer sign-out feedback visible across routes, scoped to this account. */
export function GeneralChatSignOutFeedback() {
  const navigate = useNavigate();
  const navigateRef = useRef(navigate);
  useLayoutEffect(() => { navigateRef.current = navigate; }, [navigate]);
  const userId = useAuthStore((state) => state.user?.id);

  useEffect(() => {
    if (userId === undefined) return;
    // Peer feedback also runs on routes that have never opened General Chat.
    // With storage denied, broadcasts need a local account epoch to close.
    bindGeneralChatSession(captureAuthOwner(), userId);
    const toastId = `general-chat-signout-${userId}`;
    // A persistent notice at the bottom can intercept the mobile More button
    // and its sheet. Keep all phases in the same stack, including on resize.
    const notice = { id: toastId, position: "top-center" } as const;
    let timer: number | undefined;

    const showEvent = (event: GeneralChatSignOutEvent, restored = false) => {
      if (event.userId !== userId || useAuthStore.getState().user?.id !== userId) return;
      window.clearTimeout(timer);
      const owner = captureAuthOwner();
      if (event.phase === "session-started") {
        toast.dismiss(toastId);
        bindGeneralChatSession(owner, userId);
        return;
      }
      rememberGeneralChatSignOut(owner, userId, event.sessionEpoch);
      const stillHere = () => isCurrentAuthOwner(owner) && useAuthStore.getState().user?.id === userId;
      const signInAgain = () => {
        if (!stillHere()) return;
        const operation = useAuthStore.getState().logout();
        const logoutOwner = captureAuthOwner();
        const openLogin = () => {
          if (isCurrentAuthOwner(logoutOwner)) navigateRef.current("/login", { replace: true });
        };
        void operation.then(openLogin, openLogin);
      };
      const unconfirmed = () => {
        if (!stillHere()) return;
        toast.error("General Chat sign-out could not be confirmed. Existing sessions may still be active.", {
          ...notice,
          duration: Infinity,
          action: { label: "Retry sign-out", onClick: signInAgain },
        });
      };

      if (event.phase === "pending") {
        // The initiating tab can close before it reports the server outcome.
        const remaining = event.startedAt === undefined ? (restored ? 0 : 15_000) : Math.max(0, event.startedAt + 15_000 - Date.now());
        if (remaining === 0) {
          unconfirmed();
        } else {
          toast.loading("Signing out General Chat…", { ...notice, duration: remaining });
          timer = window.setTimeout(unconfirmed, remaining);
        }
      } else if (event.generalChatRevoked) {
        toast.success("General Chat was signed out. Sign in again to reopen it.", {
          ...notice,
          duration: Infinity,
          action: { label: "Sign in again", onClick: signInAgain },
        });
      } else {
        unconfirmed();
      }
    };
    const unsubscribe = subscribeGeneralChatSignOut((event) => showEvent(event), undefined, undefined, "peers");
    const persisted = getIncompleteGeneralChatSignOut(userId);
    if (persisted) {
      showEvent(persisted.status === "pending"
        ? { ...persisted, type: "account-signout", phase: "pending" }
        : { ...persisted, type: "account-signout", phase: "final", generalChatRevoked: false }, true);
    }
    return () => {
      unsubscribe();
      window.clearTimeout(timer);
      toast.dismiss(toastId);
    };
  }, [userId]);

  return null;
}
