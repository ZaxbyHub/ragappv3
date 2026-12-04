// frontend/src/lib/shortcutBindings.ts
// Issue #573 (AC4): per-browser keyboard-shortcut rebinding, persisted under a
// localStorage key (consistent with the repo's kv-* persistence convention).
// The persisted shape is a flat map of shortcut id -> combo string, e.g.
// { "showShortcuts": "F9" }. Bindings are read at event time so a fresh hook
// mount honors whatever is persisted without waiting for store hydration.

export const SHORTCUT_BINDINGS_STORAGE_KEY = "kv-keyboard-shortcuts";

/** shortcutId -> combo string ("" never stored; absent = default). */
export type ShortcutBindings = Record<string, string>;

export function loadShortcutBindings(): ShortcutBindings {
  try {
    const raw = window.localStorage.getItem(SHORTCUT_BINDINGS_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      return {};
    }
    const bindings: ShortcutBindings = {};
    for (const [id, combo] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof combo !== "string" || combo.length === 0) {
        continue;
      }
      // Issue #775, generalized by issue #1254: a combo in the palette's
      // reserved set is dead state for EVERY id — the palette claims it on
      // every route — so a value persisted by an older build (e.g. the
      // pre-#1254 focusSearch default "Ctrl+K") is ignored here and its
      // holder falls back to its default rather than stranding the shortcut.
      // Review PRR-203: the dead entry is dropped from the NEXT write too —
      // every write path rebuilds from this filtered view — so it does not
      // survive an unrelated rebind; until then it stays unread in storage
      // and every consumer falls back to the default.
      if (PALETTE_TOGGLE_COMBOS.has(combo)) {
        continue;
      }
      bindings[id] = combo;
    }
    return dropCollidingBindings(bindings);
  } catch {
    // Corrupt or unavailable storage falls back to defaults.
    return {};
  }
}

/**
 * Shipped defaults of the rebindable window-level shortcuts, in
 * comboFromEvent's normalized form. KeyboardShortcuts compares against these
 * for conflicts, and the read-time collision rule below uses them to know
 * which combo an id holds when nothing is persisted for it.
 */
export const REBINDABLE_SHORTCUT_DEFAULTS: Readonly<Record<string, string>> = {
  focusSearch: "Ctrl+/",
  showShortcuts: "?",
};

/**
 * Review F-002 (PR #1263): a persisted binding that equals ANOTHER rebindable
 * id's effective combo would give that combo two owners — e.g. a pre-#1254
 * `showShortcuts: "Ctrl+/"`, which collides with the new focusSearch default.
 * Deterministic rule: such a persisted binding is dropped (its holder falls
 * back to its default), where "effective" means the other id's persisted
 * value or, absent one, its default. When two persisted bindings hold the
 * same combo, BOTH are dropped, so the result never depends on key order.
 * Repeats until stable, because a dropped holder's default can collide with
 * a binding that was kept. Ids outside REBINDABLE_SHORTCUT_DEFAULTS are left
 * untouched. Like the palette guard, the dropped entry disappears from
 * storage on the next write.
 */
function dropCollidingBindings(bindings: ShortcutBindings): ShortcutBindings {
  const rebindable = Object.keys(REBINDABLE_SHORTCUT_DEFAULTS);
  const effective = (id: string) => bindings[id] ?? REBINDABLE_SHORTCUT_DEFAULTS[id];
  for (;;) {
    const colliding = rebindable.filter(
      (id) =>
        id in bindings &&
        rebindable.some((other) => other !== id && effective(other) === bindings[id]),
    );
    if (colliding.length === 0) return bindings;
    for (const id of colliding) delete bindings[id];
  }
}

// Review F-002 (PR #1263): change notification so render-time consumers (the
// SessionRail <kbd> hint) follow a rebind or reset made in the shortcuts
// dialog — a sibling subtree that does not re-render them. Every write path
// below notifies; `storage` events cover writes from other tabs.
const bindingListeners = new Set<() => void>();
// The parsed bindings, cached between changes so a subscribed render does not
// read localStorage; dropped on every change and when the last subscriber
// leaves (the next mount re-reads storage).
let bindingsSnapshot: ShortcutBindings | null = null;

function notifyShortcutBindingsChanged(): void {
  bindingsSnapshot = null;
  for (const listener of bindingListeners) listener();
}

/** useSyncExternalStore subscribe: fires after any binding write or reset. */
export function subscribeShortcutBindings(listener: () => void): () => void {
  const onStorage = (e: StorageEvent) => {
    if (e.key === null || e.key === SHORTCUT_BINDINGS_STORAGE_KEY) {
      notifyShortcutBindingsChanged();
    }
  };
  bindingListeners.add(listener);
  window.addEventListener("storage", onStorage);
  return () => {
    bindingListeners.delete(listener);
    window.removeEventListener("storage", onStorage);
    if (bindingListeners.size === 0) bindingsSnapshot = null;
  };
}

/** useSyncExternalStore snapshot: the resolved bindings, stable until a change. */
export function getShortcutBindingsSnapshot(): ShortcutBindings {
  if (bindingsSnapshot === null) bindingsSnapshot = loadShortcutBindings();
  return bindingsSnapshot;
}

export function saveShortcutBinding(id: string, combo: string): void {
  try {
    const next = { ...loadShortcutBindings(), [id]: combo };
    window.localStorage.setItem(
      SHORTCUT_BINDINGS_STORAGE_KEY,
      JSON.stringify(next)
    );
  } catch {
    // Persistence failures must not break the rebind interaction itself.
  }
  notifyShortcutBindingsChanged();
}

export function clearShortcutBindings(): void {
  try {
    window.localStorage.removeItem(SHORTCUT_BINDINGS_STORAGE_KEY);
  } catch {
    // Ignore unavailable storage.
  }
  notifyShortcutBindingsChanged();
}

/** Drop a single shortcut's override (its holder reverts to the default). */
export function clearShortcutBinding(id: string): void {
  try {
    const next = loadShortcutBindings();
    if (!(id in next)) return;
    delete next[id];
    if (Object.keys(next).length === 0) {
      window.localStorage.removeItem(SHORTCUT_BINDINGS_STORAGE_KEY);
    } else {
      window.localStorage.setItem(
        SHORTCUT_BINDINGS_STORAGE_KEY,
        JSON.stringify(next)
      );
    }
  } catch {
    // Ignore unavailable storage.
  }
  notifyShortcutBindingsChanged();
}

/** The combo currently bound to `id`, or `fallback` (the shipped default). */
export function effectiveBinding(id: string, fallback: string): string {
  return loadShortcutBindings()[id] ?? fallback;
}

const MODIFIER_KEYS = new Set(["Shift", "Control", "Alt", "Meta", "Dead", "Process"]);

/**
 * Normalize a keyboard event into a comparable combo string, e.g. "?" (a
 * printable char has its modifiers baked in), "F9", "ArrowUp", or
 * "Ctrl+K" (Ctrl stands in for Cmd on mac layouts, matching the dialog's
 * existing "Ctrl/Cmd" presentation). Returns null for bare modifier presses
 * and for Escape (reserved as the capture-cancel gesture), so neither can be
 * captured as a binding.
 *
 * Review F-002 (PR #1263): AltGr is not Ctrl. Windows reports AltGr as
 * ctrlKey + altKey, and browsers that know the key report the "AltGraph"
 * modifier state; either way the event is a character typed on an
 * international layout (e.g. "/" via AltGr+Q on ABNT2), so it normalizes to
 * that character, never to a Ctrl chord. Consequence: a Ctrl+Alt chord is
 * not a Ctrl chord either. Cmd (metaKey) still always is.
 */
export function comboFromEvent(e: {
  key: string;
  ctrlKey: boolean;
  metaKey: boolean;
  altKey?: boolean;
  getModifierState?: (key: string) => boolean;
}): string | null {
  const key = e.key;
  if (key === "Escape" || MODIFIER_KEYS.has(key)) return null;
  const altGraph =
    e.getModifierState?.("AltGraph") === true || (e.ctrlKey && e.altKey === true);
  if ((e.ctrlKey && !altGraph) || e.metaKey) {
    if (key.length === 1) {
      return `Ctrl+${key.toUpperCase()}`;
    }
    return `Ctrl+${key}`;
  }
  return key;
}

/**
 * Issue #775: the command palette's toggle combos, in comboFromEvent's
 * normalized form (Ctrl stands in for Cmd). Single definition shared by the
 * palette's own keydown handler, the rebind-capture shadow refusal, and the
 * read-time guard in loadShortcutBindings — exactly one owner per combo.
 */
export const PALETTE_TOGGLE_COMBOS: ReadonlySet<string> = new Set(["Ctrl+K"]);

/**
 * Issue #1254: the focus-session-search default, in comboFromEvent's
 * normalized form. Ctrl/Cmd+K has one meaning (the command palette) on every
 * route, so the session search moved to Ctrl/Cmd+/.
 */
export const FOCUS_SEARCH_DEFAULT_COMBO = REBINDABLE_SHORTCUT_DEFAULTS.focusSearch;

/**
 * True when an event target is a text-entry surface (issue #775). Tolerates
 * non-Element targets (window/document) — they are never editable.
 */
export function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  // isContentEditable is explicitly compared (not just returned) so the
  // function always yields a real boolean even where a DOM implementation
  // reports the property as undefined (jsdom does).
  return (
    target.tagName === "INPUT" ||
    target.tagName === "TEXTAREA" ||
    target.tagName === "SELECT" ||
    target.isContentEditable === true
  );
}

/**
 * Issue #775: build a KeyboardEventInit whose comboFromEvent normalization
 * round-trips back to `combo` — used by the palette's "Show keyboard
 * shortcuts" action to drive the single existing shortcut dispatcher instead
 * of opening the dialog through a second channel.
 */
export function comboToKeyboardEventInit(combo: string): KeyboardEventInit {
  // cancelable so the receiving listener's preventDefault() is effective
  // (jsdom and browsers default KeyboardEvent to non-cancelable).
  if (combo.startsWith("Ctrl+")) {
    const key = combo.slice("Ctrl+".length);
    return { key, ctrlKey: true, cancelable: true };
  }
  return { key: combo, cancelable: true };
}

/** Shared execution guard for window/document shortcut owners. */
export function canHandleShortcutEvent(e: Pick<KeyboardEvent, "defaultPrevented" | "repeat" | "isComposing" | "target">): boolean {
  return !e.defaultPrevented && !e.repeat && !e.isComposing && !isEditableTarget(e.target);
}
