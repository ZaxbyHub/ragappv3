import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertOctagon, AlertTriangle, CheckCircle2, Circle, Loader2, XCircle } from "lucide-react";
import type { LucideIcon } from "lucide-react";

import { STAGE_LABELS } from "@/components/draft-room/labels";
import type { DraftJobStatus, DraftStage } from "@/lib/api/draftRoom";
import { cn } from "@/lib/utils";

export interface DraftStageRailProps {
  /** From `capabilities.compile_stage_order`. */
  stageOrder: string[];
  /** Attempts for the active/most recent job. */
  stages: DraftStage[];
  activeStage: string | null;
  selectedStage: string | null;
  onSelectStage: (stage: string) => void;
  jobStatus: DraftJobStatus | null;
  blockerCountsByStage?: Record<string, number>;
  warningCountsByStage?: Record<string, number>;
  /** Non-stage steps inserted into the stepper after the named stage
   *  (issue #1258: the Sources step after `intake`). Rendered in the same
   *  roving-focus set with the plain label as accessible name. */
  insertedSteps?: ReadonlyArray<{ id: string; label: string; after: string }>;
  /** Accessible name of the `<nav>`; defaults to "Compile stages". */
  navLabel?: string;
  /** Step id that carries `aria-current="step"`; falls back to
   *  `selectedStage` when not supplied. */
  selectedStep?: string | null;
  /** Called when an inserted step is selected. */
  onSelectStep?: (stepId: string) => void;
}

type RailStep =
  | { kind: "stage"; id: string }
  | { kind: "inserted"; id: string; label: string };

type StageRenderState = "pending" | "running" | "complete" | "warning" | "blocked" | "failed";

const STATE_ICONS: Record<StageRenderState, LucideIcon> = {
  pending: Circle,
  running: Loader2,
  complete: CheckCircle2,
  warning: AlertTriangle,
  blocked: AlertOctagon,
  failed: XCircle,
};

const STATE_CLASSES: Record<StageRenderState, string> = {
  pending: "text-muted-foreground border-border",
  running: "text-primary border-primary/40",
  complete: "text-success border-success/40",
  warning: "text-warning border-warning/40",
  blocked: "text-destructive border-destructive/40",
  failed: "text-destructive border-destructive/40",
};

/** The latest attempt for a stage name — retries share a stage name with a higher `attempt`. */
function latestAttempt(stages: DraftStage[], stageName: string): DraftStage | undefined {
  let latest: DraftStage | undefined;
  for (const entry of stages) {
    if (entry.stage !== stageName) continue;
    if (!latest || entry.attempt > latest.attempt) latest = entry;
  }
  return latest;
}

function deriveState(
  stage: string,
  entry: DraftStage | undefined,
  activeStage: string | null,
  jobStatus: DraftJobStatus | null,
  blockerCount: number,
  warningCount: number,
): StageRenderState {
  if (entry) {
    switch (entry.status) {
      case "completed":
        if (blockerCount > 0) return "blocked";
        if (warningCount > 0) return "warning";
        return "complete";
      case "failed":
      case "cancelled":
        return "failed";
      case "running":
        return "running";
      case "pending":
      case "skipped":
      default:
        return "pending";
    }
  }
  if (stage === activeStage && jobStatus === "running") return "running";
  return "pending";
}

/** Plain-language state description used for the accessible name and visible text. */
function describeState(
  state: StageRenderState,
  blockerCount: number,
  warningCount: number,
  errorCode: string | null | undefined,
): string {
  switch (state) {
    case "pending":
      return "pending";
    case "running":
      return "running";
    case "complete":
      return "complete";
    case "warning":
      return warningCount > 0
        ? `warning, ${warningCount} ${warningCount === 1 ? "warning" : "warnings"}`
        : "warning";
    case "blocked":
      return blockerCount > 0
        ? `blocked, ${blockerCount} ${blockerCount === 1 ? "blocker" : "blockers"}`
        : "blocked";
    case "failed":
      return errorCode ? `failed, ${errorCode}` : "failed";
    default:
      return state;
  }
}

function formatElapsed(startedAt: string | null | undefined, nowMs: number): string | null {
  if (!startedAt) return null;
  const start = new Date(startedAt).getTime();
  if (Number.isNaN(start)) return null;
  const totalSeconds = Math.max(0, Math.floor((nowMs - start) / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${seconds.toString().padStart(2, "0")}`;
}

/**
 * Wrapping rail of compile stage buttons (issue #778: a single-row scroll put
 * the right-most stages past the 320px viewport). Keyboard operable with arrow-key
 * roving focus (Left/Right, Home/End) and a single tab stop; each button's accessible name
 * states its stage's status so colour is never the only signal.
 */
export function DraftStageRail({
  stageOrder,
  stages,
  activeStage,
  selectedStage,
  onSelectStage,
  jobStatus,
  blockerCountsByStage,
  warningCountsByStage,
  insertedSteps,
  navLabel = "Compile stages",
  selectedStep,
  onSelectStep,
}: DraftStageRailProps) {
  const currentStep = selectedStep ?? selectedStage;
  // One combined step list: stageOrder interleaved with inserted steps, so
  // roving focus, tab stops and aria-current all index the same list.
  const steps = useMemo<RailStep[]>(() => {
    const list: RailStep[] = [];
    for (const stage of stageOrder) {
      list.push({ kind: "stage", id: stage });
      for (const inserted of insertedSteps ?? []) {
        if (inserted.after === stage) {
          list.push({ kind: "inserted", id: inserted.id, label: inserted.label });
        }
      }
    }
    return list;
  }, [stageOrder, insertedSteps]);

  const buttonRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const [focusedIndex, setFocusedIndex] = useState(() => Math.max(0, steps.findIndex((step) => step.id === currentStep)));
  const [announcement, setAnnouncement] = useState("");
  const lastSignatureRef = useRef("");
  const [now, setNow] = useState(() => Date.now());

  const entries = useMemo(
    () =>
      stageOrder.map((stage) => {
        const entry = latestAttempt(stages, stage);
        const blockerCount = blockerCountsByStage?.[stage] ?? 0;
        const warningCount = warningCountsByStage?.[stage] ?? 0;
        const state = deriveState(stage, entry, activeStage, jobStatus, blockerCount, warningCount);
        return { stage, entry, blockerCount, warningCount, state };
      }),
    [stageOrder, stages, activeStage, jobStatus, blockerCountsByStage, warningCountsByStage],
  );

  const hasRunningStage = entries.some((item) => item.state === "running");

  // Tick the elapsed-time display once a second, only while a stage is actually running.
  useEffect(() => {
    if (!hasRunningStage) return;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [hasRunningStage]);

  // Keep the single tab stop aligned with the caller's current selection.
  useEffect(() => {
    if (currentStep == null) return;
    const idx = steps.findIndex((step) => step.id === currentStep);
    if (idx >= 0) setFocusedIndex(idx);
  }, [currentStep, steps]);

  // Announce stage transitions only (never per-tick elapsed time) so the live region can't spam.
  useEffect(() => {
    const signature = entries.map((item) => `${item.stage}:${item.state}`).join("|");
    if (signature === lastSignatureRef.current) return;
    lastSignatureRef.current = signature;
    if (!activeStage) return;
    const active = entries.find((item) => item.stage === activeStage);
    if (!active) return;
    const label = STAGE_LABELS[active.stage] ?? active.stage;
    setAnnouncement(`${label} stage ${describeState(active.state, active.blockerCount, active.warningCount, active.entry?.error_code)}`);
  }, [entries, activeStage]);

  const handleKeyDown = useCallback(
    (event: React.KeyboardEvent<HTMLButtonElement>) => {
      const lastIndex = steps.length - 1;
      if (lastIndex < 0) return;
      let nextIndex: number | null = null;
      if (event.key === "ArrowRight") nextIndex = Math.min(focusedIndex + 1, lastIndex);
      else if (event.key === "ArrowLeft") nextIndex = Math.max(focusedIndex - 1, 0);
      else if (event.key === "Home") nextIndex = 0;
      else if (event.key === "End") nextIndex = lastIndex;
      if (nextIndex === null) return;
      event.preventDefault();
      setFocusedIndex(nextIndex);
      buttonRefs.current[steps[nextIndex].id]?.focus();
    },
    [focusedIndex, steps],
  );

  return (
    <nav aria-label={navLabel} className="w-full">
      {/* Issue #778 (WCAG 1.4.10 reflow): the rail wraps instead of
          horizontally scrolling — at 320px a min-w-max rail put the stage
          buttons outside the viewport. Desktop is unchanged (the chips fit
          one row at every wider size). */}
      <div>
        <ul className="flex flex-wrap items-stretch gap-2 p-1">
          {steps.map((step, index) => {
            if (step.kind === "inserted") {
              return (
                <li key={step.id} className="shrink-0">
                  <button
                    type="button"
                    ref={(node) => {
                      buttonRefs.current[step.id] = node;
                    }}
                    tabIndex={index === focusedIndex ? 0 : -1}
                    aria-current={step.id === currentStep ? "step" : undefined}
                    aria-label={step.label}
                    onFocus={() => setFocusedIndex(index)}
                    onKeyDown={handleKeyDown}
                    onClick={() => onSelectStep?.(step.id)}
                    className={cn(
                      "flex flex-col items-center gap-1 rounded-sm border bg-background px-3 py-2 text-xs font-medium transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
                      "text-muted-foreground border-border",
                      step.id === currentStep && "bg-accent text-accent-foreground",
                    )}
                  >
                    <span>{step.label}</span>
                  </button>
                </li>
              );
            }
            const entry = entries.find((item) => item.stage === step.id);
            const state = entry?.state ?? "pending";
            const Icon = STATE_ICONS[state];
            const label = STAGE_LABELS[step.id] ?? step.id;
            const stateText = describeState(
              state,
              entry?.blockerCount ?? 0,
              entry?.warningCount ?? 0,
              entry?.entry?.error_code,
            );
            const elapsed = state === "running" ? formatElapsed(entry?.entry?.started_at, now) : null;
            return (
              <li key={step.id} className="shrink-0">
                <button
                  type="button"
                  ref={(node) => {
                    buttonRefs.current[step.id] = node;
                  }}
                  tabIndex={index === focusedIndex ? 0 : -1}
                  aria-current={step.id === currentStep ? "step" : undefined}
                  aria-label={`${label}, ${stateText}`}
                  onFocus={() => setFocusedIndex(index)}
                  onKeyDown={handleKeyDown}
                  onClick={() => onSelectStage(step.id)}
                  className={cn(
                    "flex flex-col items-center gap-1 rounded-sm border bg-background px-3 py-2 text-xs font-medium transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
                    STATE_CLASSES[state],
                    step.id === currentStep && "bg-accent text-accent-foreground",
                  )}
                >
                  <Icon
                    aria-hidden="true"
                    className={cn("h-4 w-4", state === "running" && "animate-spin motion-reduce:animate-none")}
                  />
                  <span>{label}</span>
                  {state === "running" && elapsed && (
                    <span aria-hidden="true" className="text-2xs text-muted-foreground">
                      {elapsed}
                    </span>
                  )}
                  {state === "warning" && (
                    <span className="text-2xs">
                      {entry?.warningCount} {entry?.warningCount === 1 ? "warning" : "warnings"}
                    </span>
                  )}
                  {state === "blocked" && (
                    <span className="text-2xs">
                      {entry?.blockerCount} {entry?.blockerCount === 1 ? "blocker" : "blockers"}
                    </span>
                  )}
                  {state === "failed" && entry?.entry?.error_code && <span className="text-2xs">{entry.entry.error_code}</span>}
                </button>
              </li>
            );
          })}
        </ul>
      </div>
      <div aria-live="polite" className="sr-only">
        {announcement}
      </div>
    </nav>
  );
}
