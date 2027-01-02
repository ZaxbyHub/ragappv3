import { toast } from "sonner";
import { captureAuthOwner, isCurrentAuthOwner } from "@/lib/api/auth-lifecycle";
import type { LogoutResult } from "@/stores/useAuthStore";

const observed = new WeakSet<Promise<LogoutResult>>();
const incomplete = "This tab was cleared. Sign-out is incomplete. Check your other tabs and sign out again.";

// Desktop and mobile controls can share one store request. Its owner is
// reserved synchronously by logout(), before either control subscribes.
export function reportLogout(operation: Promise<LogoutResult>, onComplete?: () => void) {
  if (observed.has(operation)) return;
  observed.add(operation);
  const owner = captureAuthOwner();
  return operation.then(
    (result) => {
      if (!isCurrentAuthOwner(owner)) return;
      if (result?.generalChatRevoked === true) {
        toast.success("Signed out. Existing General Chat sessions were revoked.");
      } else {
        toast.error(incomplete);
      }
      onComplete?.();
    },
    () => {
      if (isCurrentAuthOwner(owner)) toast.error(incomplete);
    },
  );
}
