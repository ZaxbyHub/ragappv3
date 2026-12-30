// frontend/src/components/layout/ActivityTray.tsx
//
// Shell-level Activity tray (issue #784, [Workstream M] PR 4 of 4): the one
// server-sourced surface listing running and recent background jobs of all
// five families (ingest / wiki / draft-room / kms / reindex), mounted by
// PageShell on every authenticated route. Rows come from useActivityJobs —
// server state, never the client upload store — so a reload or another tab
// loses nothing. Cancel reaches wiki / draft-room / ingest server clients;
// Retry reaches the wiki / draft-room ones. The per-page panels
// (WikiJobsPanel, DraftWorkspace's cancel UI, KMSPage) stay untouched.
//
// Markup contract pinned by the frozen acceptance checks
// (ActivityTray.m04.test.tsx / PageShell.m04.test.tsx): exactly one
// role="region" landmark named "Activity"; rows are listitems visible by
// default; the family renders verbatim ("draft-room", not "Draft Room");
// exactly one phase text element per row (raw status is never also
// rendered); row keys never appear as DOM text; buttons are named plain
// "Cancel" / "Retry".

import { useContext, useEffect, useRef, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useActivityJobs } from "@/hooks/useJobStatus";
import type { ActivityJobRow } from "@/hooks/useJobStatus";
import { UploadActivityTimeline } from "./UploadActivityTimeline";
import { cancelDocumentIngest } from "@/lib/api";
import {
  cancelDraftJob,
  draftRoomKeys,
  isDraftRoomErrorCode,
  retryDraftJob,
} from "@/lib/api/draftRoom";
import { cancelWikiJob, retryWikiJob } from "@/lib/api/wiki";
import { useChatShellStore } from "@/stores/useChatShellStore";
import {
  Activity,
  ChevronDown,
  Loader2,
  RotateCcw,
  XCircle,
} from "lucide-react";

function completedUploadGroups(rows: ActivityJobRow[]) {
  const groups = new Map<string, ActivityJobRow[]>();
  for (const row of rows) {
    const key = row.upload?.upload_group_key;
    if (!key) continue;
    const group = groups.get(key);
    if (group) group.push(row);
    else groups.set(key, [row]);
  }
  for (const [key, group] of groups) {
    if (group.some((row) => !row.terminal || (row.upload?.upload_group?.active_count ?? 0) > 0)) groups.delete(key);
  }
  return groups;
}

function rowPhaseTone(row: ActivityJobRow): string {
  if (row.status === "failed") {
    return "text-destructive";
  }
  return "text-muted-foreground";
}

/**
 * HTTP status of an action failure, in either error shape this repo's API
 * client produces: the response interceptor's normalized Error (top-level
 * `status`, original error under `originalError`) or a raw AxiosError
 * (`.response.status`). Mirrors the shape-tolerance convention of
 * `logApiFailure` (core.ts) and `httpStatusOf` (useJobStatus.ts).
 */
function errorStatus(e: unknown): number | undefined {
  const candidate = e as {
    status?: number;
    response?: { status?: number };
    originalError?: { response?: { status?: number } };
  } | null;
  return (
    candidate?.status ??
    candidate?.response?.status ??
    candidate?.originalError?.response?.status
  );
}

/** Persisted collapse preference (#1158 AC1): the tray remounts on every
 * route change (PageShell per-route), so the Hide choice must live outside
 * the component or every navigation re-expands it. Read by a lazy
 * initializer; written ONLY by an explicit user toggle (Hide / expand), never
 * on mount (#1256 Decision B), so the viewport default below is not frozen
 * into storage by a mere visit. */
const COLLAPSED_STORAGE_KEY = "activity-tray-collapsed";

/** One-time reset of the preference (#1256 F-001). Builds before #1256 wrote
 * `activity-tray-collapsed` on EVERY mount, so a returning browser holds an
 * automatic value that would beat the phone default below. The first tray
 * initialization in a browser without this marker discards that legacy value
 * and writes the marker; from then on only an explicit toggle writes the key,
 * and a stored value wins. A "new-build preference" is therefore exactly the
 * marker plus the key. */
const PREF_VERSION_STORAGE_KEY = "activity-tray-pref-version";
const PREF_VERSION = "2";

/** The stored collapsed preference, or null when none is stored (or storage
 * is unavailable). Runs the one-time legacy reset first; idempotent, so a
 * StrictMode double initializer call is harmless. */
function readCollapsedPreference(): boolean | null {
  try {
    if (localStorage.getItem(PREF_VERSION_STORAGE_KEY) !== PREF_VERSION) {
      localStorage.removeItem(COLLAPSED_STORAGE_KEY);
      localStorage.setItem(PREF_VERSION_STORAGE_KEY, PREF_VERSION);
    }
    const stored = localStorage.getItem(COLLAPSED_STORAGE_KEY);
    // A stored "true"/"false" always wins (#1158 persistence contract).
    if (stored === "true" || stored === "false") return stored === "true";
  } catch {
    // Storage unavailable: fall through to the viewport default.
  }
  return null;
}

/** Below md (768px) the tray starts collapsed when no preference is stored
 * (#1256 U-01): an expanded panel covers most of a phone screen. */
const MOBILE_DEFAULT_COLLAPSED_BELOW = 768;

export function ActivityTray({ placement = "overlay" }: { placement?: "overlay" | "dock" }) {
  const { rows, loading, refresh } = useActivityJobs();
  const [collapsed, setCollapsed] = useState(() => {
    const stored = readCollapsedPreference();
    if (stored !== null) return stored;
    return (
      typeof window !== "undefined" &&
      window.innerWidth < MOBILE_DEFAULT_COLLAPSED_BELOW
    );
  });
  function setCollapsedByUser(next: boolean) {
    // Persist only a real change (#1256 F-004): a click on the header of an
    // already-expanded tray is a no-op and must not freeze the current
    // viewport default into storage.
    if (next === collapsed) return;
    setCollapsed(next);
    try {
      localStorage.setItem(COLLAPSED_STORAGE_KEY, String(next));
    } catch {
      // Quota/private-mode: the preference stays session-only.
    }
  }
  // #1256: below lg, while the evidence sheet is open (either snap), the
  // tray ignores `--composer-clearance` and keeps its floor anchor, so it
  // stays behind the sheet (z-50 over the tray's z-40) as on master and
  // reappears in place when the sheet closes. The user's collapsed state is
  // neither changed nor persisted. `=== true` tolerates partial store mocks.
  const behindSheet = useChatShellStore((s) => s.evidenceSheetOpen) === true;
  const docked = placement === "dock";
  const activeCount = rows.filter((r) => !r.terminal).length;
  const completedGroups = completedUploadGroups(rows);
  // Row-keyed in-flight marker: the clicked action's button is disabled
  // until its request settles, so a double-click cannot double-POST
  // (PRR-006 / review F-005c).
  const [pendingKey, setPendingKey] = useState<string | null>(null);
  // Rows whose Cancel/Retry the server refused with 403 (cancel requires
  // per-file vault admin; wiki/draft retry requires vault write): stop
  // offering affordances that can only ever fail for this user (PRR-005 /
  // review F-009).
  const deniedCancelKeysRef = useRef<Set<string>>(new Set());
  const sectionRef = useRef<HTMLElement | null>(null);
  const focusedKeyRef = useRef<string | null>(null);
  const focusInTrayRef = useRef(false);
  // #1256: the job list is itself a tab stop; true while it holds focus, so
  // the guard below can restore focus when the list unmounts under it.
  const listFocusedRef = useRef(false);
  // R8 (Stage B + r2 follow-up): the null-blur disambiguation callbacks must
  // not outlive a NEWER in-tray focus — a stale callback would clear the
  // marker for a row focused after the blur and disable its later
  // restoration. Multiple callbacks can pend (row blur → header blur → …);
  // ANY newer in-tray focus cancels ALL of them.
  const pendingBlurIdsRef = useRef<Set<number>>(new Set());
  const prevRowKeysRef = useRef<Set<string>>(new Set());

  // Context-optional client read (#911): the real app always mounts the
  // provider, but shell-level tests render the tray bare — useQueryClient
  // throws there. A missing client degrades the worker_unavailable
  // capabilities refetch to a no-op, which is the correct behavior for a
  // consumer with no cache to invalidate.
  const queryClient = useContext(QueryClientContext);
  // #905: a tray Retry's Idempotency-Key is bound to the retry identity
  // (draft + parent job), not to request settlement — a second click on the
  // same (not yet refreshed) failed row replays the same key, while a new
  // parent job rotates it naturally.
  const retryKeysRef = useRef<Map<string, string>>(new Map());

  function retryKeyFor(draftId: number, jobId: number): string {
    const identity = `${draftId}:${jobId}`;
    let key = retryKeysRef.current.get(identity);
    if (key == null) {
      key =
        typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
          ? crypto.randomUUID()
          : `draft-retry-${Date.now()}-${Math.random().toString(36).slice(2)}`;
      retryKeysRef.current.set(identity, key);
    }
    return key;
  }

  function invalidateCapabilitiesOnWorkerError(err: unknown) {
    // #911: a worker_unavailable rejection means the server-side liveness
    // read just changed — refetch capabilities now instead of waiting out
    // the stale window. Other 503s say nothing about worker liveness.
    if (isDraftRoomErrorCode(err, "worker_unavailable")) {
      queryClient?.invalidateQueries({
        queryKey: draftRoomKeys.capabilities(),
      });
    }
  }

  async function runAction(
    row: ActivityJobRow,
    action: () => Promise<unknown>,
    failureLabel: string,
  ) {
    setPendingKey(row.key);
    try {
      await action();
    } catch (e) {
      if (row.family === "draft-room") {
        invalidateCapabilitiesOnWorkerError(e);
      }
      if (errorStatus(e) === 403) {
        // A 403 means this user lacks the server-side gate for that action
        // on that row: stop offering an affordance that can only ever fail.
        deniedCancelKeysRef.current.add(row.key);
      }
      // 403 (vault-admin gate) and 409 (already finished) surface as the
      // server's message; the next poll reconciles the row either way.
      toast.error(e instanceof Error ? e.message : failureLabel);
    } finally {
      setPendingKey(null);
      // Optional-chained because the hook's test doubles return only
      // { rows, loading } (frozen mock contract).
      refresh?.();
    }
  }

  function handleCancel(row: ActivityJobRow) {
    if (row.family === "wiki" && row.jobId != null && row.vaultId != null) {
      return runAction(
        row,
        () => cancelWikiJob(row.jobId as number, row.vaultId as number),
        "Cancel failed",
      );
    }
    if (
      row.family === "draft-room" &&
      row.draftId != null &&
      row.jobId != null
    ) {
      return runAction(
        row,
        () => cancelDraftJob(row.draftId as number, row.jobId as number),
        "Cancel failed",
      );
    }
    if (row.family === "ingest" && row.fileId != null) {
      return runAction(
        row,
        () => cancelDocumentIngest(row.fileId as string),
        "Cancel failed",
      );
    }
    return Promise.resolve();
  }

  function handleRetry(row: ActivityJobRow) {
    if (row.family === "wiki" && row.jobId != null && row.vaultId != null) {
      return runAction(
        row,
        () => retryWikiJob(row.jobId as number, row.vaultId as number),
        "Retry failed",
      );
    }
    if (
      row.family === "draft-room" &&
      row.draftId != null &&
      row.jobId != null
    ) {
      return runAction(
        row,
        () =>
          retryDraftJob(
            row.draftId as number,
            row.jobId as number,
            {},
            retryKeyFor(row.draftId as number, row.jobId as number),
          ),
        "Retry failed",
      );
    }
    return Promise.resolve();
  }

  // Focus guard (PRR-029, redesigned #1158): a poll tick can unmount the
  // focused row (a successful cancel removes it; the terminal cap ages it
  // out) — restore focus to the tray header instead of dropping it to
  // <body>. The decision runs in a passive effect on the NEW row set, using
  // focus facts captured BEFORE the removal, and all refs are read and
  // written inside the effect (no render-phase writes — StrictMode-safe):
  //   - onFocusCapture on a row control records the focused row key and
  //     marks focus-in-tray;
  //   - a focusout whose relatedTarget is a CONCRETE node outside the tray
  //     marks a deliberate move (focus intentionally left) — a focusout
  //     with relatedTarget null is the node-removal signature and leaves
  //     the in-tray marker intact, so restoration still fires;
  //   - when the recorded row disappears from the new set and focus had not
  //     deliberately left, focus lands on the header; focus deliberately
  //     moved outside is never stolen back.
  useEffect(() => {
    // r1-critic F-4 (StrictMode): prev/current are computed and the ref is
    // written INSIDE the effect — no render-phase ref write, so a
    // StrictMode double render cannot make prev == current and silently
    // disable the guard.
    const prevKeys = prevRowKeysRef.current;
    const currentKeys = new Set(rows.map((r) => r.key));
    const focusedKey = focusedKeyRef.current;
    // R8 (r2 critic + Stage B round): restore only when focus has nowhere
    // better to be — nowhere (null), body (the node-removal case), or a
    // DETACHED node (jsdom leaves activeElement on the removed row control;
    // a real browser moves it to body). A CONNECTED in-tray element is a
    // deliberate move (e.g. row -> Hide) and is NEVER stolen from — the
    // removed-row case can only present as detached/body/null.
    const active = document.activeElement;
    const focusCleared =
      active === null ||
      active === document.body ||
      !(active instanceof Node && active.isConnected);
    if (
      focusedKey &&
      !currentKeys.has(focusedKey) &&
      prevKeys.has(focusedKey) &&
      focusInTrayRef.current &&
      focusCleared
    ) {
      focusedKeyRef.current = null;
      focusInTrayRef.current = false;
      sectionRef.current
        ?.querySelector<HTMLButtonElement>("button[aria-expanded]")
        ?.focus();
    } else if (rows.length === 0 && listFocusedRef.current && focusCleared) {
      // #1256: the focused job list unmounted with its last row.
      listFocusedRef.current = false;
      sectionRef.current
        ?.querySelector<HTMLButtonElement>("button[aria-expanded]")
        ?.focus();
    }
    prevRowKeysRef.current = currentKeys;
  }, [rows]);

  return (
    // Floating mode is stacked ABOVE the upload indicator on both breakpoints:
    // the indicator
    // is `bottom-20 right-4 z-50` on mobile and `md:bottom-4` on desktop, so
    // the tray's previous `bottom-20` anchor sat exactly under it and the
    // upload card painted over the tray's only affordance (PRR-027 /
    // review F-002, execution-proven at 375x812).
    // Desktop anchor raised to `md:bottom-54` (216px, #1158 AC7): the old
    // `md:bottom-24` (96px) intersected the chat composer's Send control at
    // 1024x768 (15px) and the documents table band at 1280x800/1440x900
    // (5px/105px, covering the last row's action buttons) — measured at
    // base in the trace geometry probe. 216px clears every measured band
    // with >=15px margin; the expanded box grows upward, so the bottom edge
    // is the only collision surface.
    // #1256 (U-01): on /chat the Composer publishes `--composer-clearance`
    // (viewport bottom to its top edge, +8px), so the tray sits above the
    // composer however tall it wraps. `max()` keeps 10rem/13.5rem (the old
    // `bottom-40`/`md:bottom-54`) as the floor: the tray only ever moves up,
    // and routes without a clearance keep the #1158 anchors exactly. The
    // clearance itself is capped so a composer pushed high (a tall draft on a
    // short viewport) cannot lift the tray over the chat header: the header
    // is `h-14` (its bottom measures 56px at 320-1440px widths), so the tray
    // keeps its top edge at or below 4rem (an 8px gap). The cap is 100dvh
    // minus that 4rem and the tray's own chrome: 5rem expanded (header + Hide rows with an
    // empty list measure 79px), 2.5rem for the collapsed pill (38px). When
    // even the pill cannot fit between the header and the composer, it sits
    // over the composer's top, never over the header. The floor still wins
    // over that cap.
    // On /documents the table publishes `--documents-clearance` the same way
    // (viewport bottom to the table's top edge, +8px; DocumentTable.tsx): the
    // fixed `md:bottom-54` only cleared the All Vaults layout, and a selected
    // vault lifts the table under it (the upload dropzone drops a 52px
    // notice). The anchor takes the larger of the two clearances (only one
    // is ever published), under the same floor and cap; routes that publish
    // neither keep the #1158 anchors.
    // While the below-lg evidence sheet is open (`behindSheet`) the anchor is
    // the plain floor with no clearance term, behind the sheet.
    // Dock mode skips viewport anchors and stays in PageShell's flex flow.
    // Its scroll area is capped by the viewport so a long job list remains
    // compact while keeping the Activity controls available.
    // A labelled <section> carries the region landmark role implicitly —
    // AC1's `getByRole("region", { name: /activity/i })` resolves against
    // the implicit role (jsx-a11y forbids the explicit attribute).
    <section
      ref={sectionRef}
      aria-label="Activity"
      className={
        docked
          ? "relative w-full min-w-0 shrink-0 border-t bg-background"
          : behindSheet
          ? "fixed bottom-40 right-4 z-40 w-80 max-w-[calc(100vw-2rem)] md:bottom-54"
          : collapsed
            ? "fixed right-4 z-40 w-80 max-w-[calc(100vw-2rem)] bottom-[max(10rem,min(max(var(--composer-clearance,0px),var(--documents-clearance,0px)),100dvh-6.5rem))] md:bottom-[max(13.5rem,min(max(var(--composer-clearance,0px),var(--documents-clearance,0px)),100dvh-6.5rem))]"
            : "fixed right-4 z-40 w-80 max-w-[calc(100vw-2rem)] bottom-[max(10rem,min(max(var(--composer-clearance,0px),var(--documents-clearance,0px)),100dvh-9rem))] md:bottom-[max(13.5rem,min(max(var(--composer-clearance,0px),var(--documents-clearance,0px)),100dvh-9rem))]"
      }
      onBlurCapture={(e) => {
        // Deliberate external focus ONLY: a focusout whose relatedTarget is
        // a concrete node outside the tray means the user moved focus away
        // on purpose — never steal it back.
        const to = e.relatedTarget;
        if (
          to instanceof Node &&
          !(to as HTMLElement).closest?.('[aria-label="Activity"]')
        ) {
          focusInTrayRef.current = false;
          return;
        }
        if (to == null) {
          // R8 (r2, execution-proven): a null relatedTarget is shared by two
          // different events — the focused node being REMOVED (keep the
          // marker so the guard restores to the header) and a DELIBERATE
          // blur to <body>, e.g. clicking a non-focusable page region
          // (clear it — never steal focus back). Indistinguishable at
          // dispatch time; disambiguate after a macrotask, when a removed
          // node is disconnected but a live one is still in the document.
          const blurred = e.target;
          const id = window.setTimeout(() => {
            pendingBlurIdsRef.current.delete(id);
            if (blurred instanceof Node && blurred.isConnected) {
              focusInTrayRef.current = false;
            }
          }, 0);
          pendingBlurIdsRef.current.add(id);
        }
      }}
    >
      <div className={docked
        ? "grid grid-cols-[minmax(0,1fr)_auto] items-center"
        : "rounded-lg border bg-background/95 shadow-lg backdrop-blur"}
      >
        <button
          type="button"
          aria-expanded={!collapsed}
          onClick={() => {
            // Expand-only by design: an automated helper (or a user) can
            // click "Activity" while the first poll is still in flight, and
            // that in-flight click must never hide the rows that land a
            // moment later (observed live against the built app — the
            // decision-time-empty click raced the first fetch). Collapsing
            // is owned by the Hide button inside the expanded list.
            setCollapsedByUser(false);
          }}
          className="flex w-full items-center gap-2 px-3 py-2 text-sm font-medium text-foreground"
        >
          {loading ? (
            <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          ) : (
            <Activity className="h-4 w-4" aria-hidden="true" />
          )}
          Activity{activeCount > 0 ? ` (${activeCount})` : ""}
        </button>
        {/* Screen-reader status channel for poll-driven job churn (the
            count itself changes as jobs start/finish; row-level text would
            be too chatty to announce) — PRR-028 / review F-007. */}
        <span className="sr-only" aria-live="polite">
          {activeCount === 0
            ? "No active background jobs"
            : `${activeCount} active background job${activeCount === 1 ? "" : "s"}`}
        </span>
        {!collapsed && (
          <div className={docked
            ? "flex items-center justify-end px-3"
            : "flex items-center justify-end border-t px-3 py-1"}
          >
            <button
              type="button"
              onClick={() => {
                sectionRef.current?.querySelector<HTMLButtonElement>("button[aria-expanded]")?.focus();
                setCollapsedByUser(true);
              }}
              className="flex min-h-6 items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
            >
              <ChevronDown className="h-3 w-3" aria-hidden="true" />
              Hide
            </button>
          </div>
        )}
        {!collapsed && rows.length > 0 && (
          // Floating mode keeps its 18rem cap but never grows past the
          // space above the anchor (the same expression the section's
          // `bottom` uses, per breakpoint) minus 5rem for the header/Hide
          // rows and 4rem for the chat header, so the whole panel fits
          // between the chat header and the composer (or above the
          // documents table: the larger clearance, as in `bottom`). The 4rem applies only
          // on /chat, written `min(4rem, clearance)`: the composer's
          // clearance always exceeds 4rem there, and without a composer it
          // is 0, so other routes keep the composer-free formula (a
          // 360px-tall viewport would otherwise squeeze the list to zero). Behind the evidence sheet (plain floor anchor) the
          // list is capped so the whole panel stays under the sheet's 45vh
          // peek top: 45vh minus the floor (10rem / md:13.5rem), the
          // header/Hide rows (5rem) and an 0.5rem margin. Keep the 45vh in
          // sync with ChatShell's SheetContent peek and <main> padding
          // (ActivityTray.mobileDefault.test.tsx fails when they differ). At the 85vh snap the panel
          // is covered either way.
          // Dock mode uses its own compact viewport-relative cap. tabIndex:
          // either cap can make the list scroll, and kms/reindex
          // rows carry no buttons, so the region must be focusable itself
          // (axe scrollable-region-focusable). The list only renders with
          // rows, so the tab stop is unconditional.
          <ul
            // eslint-disable-next-line jsx-a11y-x/no-noninteractive-tabindex -- scrollable region whose kms/reindex rows have no buttons must be keyboard reachable (axe scrollable-region-focusable)
            tabIndex={0}
            aria-label="Background jobs"
            onFocus={(e) => {
              listFocusedRef.current = e.target === e.currentTarget;
              if (listFocusedRef.current) {
                // A newer list focus outlives any pending null-blur check.
                for (const id of pendingBlurIdsRef.current) {
                  window.clearTimeout(id);
                }
                pendingBlurIdsRef.current.clear();
              }
            }}
            onBlur={(e) => {
              if (e.target !== e.currentTarget) return;
              if (e.relatedTarget != null) {
                listFocusedRef.current = false;
                return;
              }
              // R8 parity with the row guard (#1256 F-002): a null
              // relatedTarget is either the list unmounting (keep the flag
              // so the guard restores focus to the header) or a deliberate
              // blur to <body> (clear it, never steal focus back). Decide
              // after a macrotask: a removed list is disconnected by then.
              const blurred = e.currentTarget;
              const id = window.setTimeout(() => {
                pendingBlurIdsRef.current.delete(id);
                if (blurred.isConnected && document.activeElement !== blurred) {
                  listFocusedRef.current = false;
                }
              }, 0);
              pendingBlurIdsRef.current.add(id);
            }}
            className={
              docked
                ? "col-span-2 min-w-0 max-h-[min(22dvh,7rem)] overflow-y-auto border-t px-3 py-2 md:max-h-[min(25dvh,12rem)]"
                : behindSheet
                ? "max-h-[clamp(0px,calc(45vh-15.5rem),18rem)] md:max-h-[clamp(0px,calc(45vh-19rem),18rem)] overflow-y-auto px-3 py-2"
                : "max-h-[clamp(0px,calc(100dvh-max(10rem,min(max(var(--composer-clearance,0px),var(--documents-clearance,0px)),100dvh-9rem))-5rem-min(4rem,var(--composer-clearance,0px))),18rem)] md:max-h-[clamp(0px,calc(100dvh-max(13.5rem,min(max(var(--composer-clearance,0px),var(--documents-clearance,0px)),100dvh-9rem))-5rem-min(4rem,var(--composer-clearance,0px))),18rem)] overflow-y-auto px-3 py-2"
            }
          >
            {rows.filter((row) => !completedGroups.has(row.upload?.upload_group_key ?? "")).map((row) => {
              const denied = deniedCancelKeysRef.current.has(row.key);
              const cancellable = row.cancellable && !denied;
              const retryable = row.retryable && !denied;
              const pending = pendingKey === row.key;
              return (
                <li
                  key={row.key}
                  onFocusCapture={() => {
                    focusedKeyRef.current = row.key;
                    focusInTrayRef.current = true;
                    for (const id of pendingBlurIdsRef.current) {
                      window.clearTimeout(id);
                    }
                    pendingBlurIdsRef.current.clear();
                  }}
                  className="flex flex-col gap-1 border-b py-2 last:border-b-0"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-medium uppercase tracking-wide text-foreground">
                      {row.family}
                    </span>
                    <span className={`text-xs ${rowPhaseTone(row)}`}>
                      {row.phase}
                    </span>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <span
                      className="truncate text-xs text-foreground"
                      title={row.title}
                    >
                      {row.title}
                    </span>
                    <span className="flex shrink-0 items-center gap-1">
                      {cancellable && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-7 px-2 text-xs"
                          disabled={pending}
                          onClick={() => {
                            void handleCancel(row);
                          }}
                        >
                          <XCircle
                            className="mr-1 h-3 w-3"
                            aria-hidden="true"
                          />
                          Cancel
                        </Button>
                      )}
                      {retryable && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-7 px-2 text-xs"
                          disabled={pending}
                          onClick={() => {
                            void handleRetry(row);
                          }}
                        >
                          <RotateCcw
                            className="mr-1 h-3 w-3"
                            aria-hidden="true"
                          />
                          Retry
                        </Button>
                      )}
                    </span>
                  </div>
                  {row.upload && <UploadActivityTimeline details={row.upload} documentId={row.fileId} />}
                </li>
              );
            })}
            {[...completedGroups].map(([key, group]) => {
              const totals = group[0].upload?.upload_group;
              const failures = totals?.unresolved_failure_count ?? group.filter((row) => row.status === "failed" || row.status === "error").length;
              const label = `Completed upload · ${totals?.total_count ?? group.length} files`;
              return (
                <li key={key} className="border-b py-2 last:border-b-0">
                  <p className="text-xs">{failures} unresolved {failures === 1 ? "failure" : "failures"}</p>
                  <details className="text-xs">
                    <summary className="cursor-pointer" aria-label={`${label}, includes ${group[0].title}`}>{label}</summary>
                    {totals?.partial && <p>Showing {group.length} files in this group.</p>}
                    <ul aria-label="Upload outcomes" className="pl-3">
                      {group.map((row) => (
                        <li key={row.key} className="py-1">
                          <p>{row.title} · {row.phase}</p>
                          {row.upload && <UploadActivityTimeline details={row.upload} documentId={row.fileId} />}
                        </li>
                      ))}
                    </ul>
                  </details>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </section>
  );
}
