import { toast } from "sonner";
import { AuthTransportTimeoutError, captureAuthOwner, isCurrentAuthOwner } from "@/lib/api/auth-lifecycle";
import type { LogoutResult } from "@/stores/useAuthStore";

const observed = new WeakMap<Promise<LogoutResult>, { onComplete?: () => void }>();
const incomplete = "This tab was cleared. Sign-out is incomplete. Check your other tabs and sign out again.";

// Desktop and mobile controls can share one store request. Its owner is
// reserved synchronously by logout(), before either control subscribes.
export function reportLogout(operation: Promise<LogoutResult>, onComplete?: () => void) {
  const waiting = observed.get(operation);
  if (waiting) {
    waiting.onComplete ??= onComplete;
    return;
  }
  const observer = { onComplete };
  observed.set(operation, observer);
  const owner = captureAuthOwner();
  return operation.then(
    (result) => {
      if (!isCurrentAuthOwner(owner)) return;
      if (result?.generalChatRevoked === true) {
        toast.success("Signed out. Existing General Chat sessions were revoked.");
      } else {
        toast.error(incomplete);
      }
      observer.onComplete?.();
    },
    (error: unknown) => {
      if (!isCurrentAuthOwner(owner)) return;
      toast.error(incomplete);
      // The store clears this owner's local session before surfacing a timeout.
      if (error instanceof AuthTransportTimeoutError) observer.onComplete?.();
    },
  );
}
