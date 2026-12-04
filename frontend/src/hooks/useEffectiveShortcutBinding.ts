import { useSyncExternalStore } from "react";
import {
  getShortcutBindingsSnapshot,
  subscribeShortcutBindings,
} from "@/lib/shortcutBindings";

/**
 * Review F-002 (PR #1263): the combo bound to `id` (persisted override or
 * `fallback`). Storage is re-read only on mount and when a binding is written
 * or reset (in this tab, or in another one via the `storage` event), so a
 * render-time display such as the SessionRail <kbd> hint follows a rebind
 * without reading localStorage on every render.
 */
export function useEffectiveShortcutBinding(id: string, fallback: string): string {
  const bindings = useSyncExternalStore(subscribeShortcutBindings, getShortcutBindingsSnapshot);
  return bindings[id] ?? fallback;
}
