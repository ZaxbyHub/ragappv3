import { Progress } from "@/components/ui/progress";
import { cn } from "@/lib/utils";
import type { Document } from "@/lib/api";
import type { UploadFile } from "@/stores/useUploadStore";

export function documentField<T>(doc: Document, key: string): T | null {
  const directValue = (doc as unknown as Record<string, unknown>)[key];
  if (directValue !== undefined && directValue !== null) {
    return directValue as T;
  }
  const metadataValue = doc.metadata?.[key];
  return metadataValue === undefined || metadataValue === null ? null : (metadataValue as T);
}

// Phase wire-value -> user-facing label map: the ONE phase vocabulary (issue
// #1166 AC1, maintainer extra X2). Keep in sync with backend
// `services/document_progress.py::ALL_PHASES`. The upload store derives its
// `phaseLabel` from here too.
const PHASE_LABELS: Record<string, string> = {
  queued: "Queued",
  parsing: "Parsing",
  extracting_text: "Extracting text",
  chunking: "Chunking",
  embedding: "Embedding",
  writing_index: "Writing index",
  indexed: "Indexed",
  error: "Error",
  cancelled: "Cancelled",
};

/** Human label for a raw backend phase (an unknown phase passes through). */
export function phaseLabelFor(phase?: string | null): string | null {
  if (!phase) return null;
  return PHASE_LABELS[phase] ?? phase;
}

interface StageFields {
  /** Document status vocabulary (pending / processing / indexed / partial / error / failed). */
  status: string;
  phase?: string | null;
  phaseMessage?: string | null;
  errorMessage?: string | null;
  chunksFailed?: number | null;
}

function failureDescriptionFor({ errorMessage, chunksFailed }: StageFields): string | null {
  return (
    errorMessage ??
    (chunksFailed != null && chunksFailed > 0
      ? `${chunksFailed.toLocaleString()} chunks failed to embed`
      : null)
  );
}

/**
 * The ONE stage vocabulary for a document's ingest (issue #1166 AC1): the
 * documents table row, the upload queue and the Activity tray all derive
 * their stage label here, so a file shows the same stage on every surface.
 */
export function stageLabel(fields: StageFields): string {
  const { status, phase, phaseMessage } = fields;
  // LIVE-03: "partial" is a terminal completed-with-failures state — the
  // pipeline finished but some chunks failed to embed. Never render it as a
  // pending/"Waiting" state.
  if (status === "partial") {
    return failureDescriptionFor(fields) ?? "Completed with failures";
  }
  const isFailed = status === "error" || status === "failed";
  // A server message is already human; a bare phase is humanized (X2).
  return (
    phaseMessage ??
    phaseLabelFor(phase) ??
    (isFailed ? "Failed" : status === "indexed" ? "Complete" : "Waiting")
  );
}

/**
 * Stage label for an upload-queue row. Byte-transfer states exist only in
 * the queue (no document row yet); once the server has the file, the label
 * comes from the shared document vocabulary above, fed with the same status
 * snapshot fields the table row reads.
 */
export function uploadStageLabel(upload: UploadFile): string {
  switch (upload.status) {
    case "pending":
      return "Pending";
    case "uploading":
      return "Uploading";
    case "partial":
      // Terminal completed-with-failures (X1): the same words as the table
      // row, which reads the document's error_message.
      return stageLabel({ status: "partial", errorMessage: upload.error ?? null });
    case "cancelled":
      // A server-side cancel lands phase "cancelled" + its message on the
      // document row; a queue-only cancel (never sent) has no server stage.
      return upload.phaseMessage || upload.phase
        ? stageLabel({ status: "cancelled", phase: upload.phase, phaseMessage: upload.phaseMessage })
        : "Cancelled";
    default:
      return stageLabel({
        status: upload.status === "indexing" ? "processing" : upload.status,
        phase: upload.phase,
        phaseMessage: upload.phaseMessage,
      });
  }
}

export function documentProgress(doc: Document) {
  const status = (doc.metadata?.status as string | undefined) ?? "";
  const phase = documentField<string>(doc, "phase");
  const phaseMessage = documentField<string>(doc, "phase_message");
  const errorMessage = documentField<string>(doc, "error_message");
  const chunksFailed = documentField<number>(doc, "chunks_failed");
  const progressPercent = documentField<number>(doc, "progress_percent");
  const processedUnits = documentField<number>(doc, "processed_units");
  const totalUnits = documentField<number>(doc, "total_units");
  const unitLabel = documentField<string>(doc, "unit_label");
  const isFailed = status === "error" || status === "failed";
  const isActive = status === "pending" || status === "processing";
  const isPartial = status === "partial";
  const stage = { status, phase, phaseMessage, errorMessage, chunksFailed };
  const failureDescription = failureDescriptionFor(stage);
  const label = stageLabel(stage);
  const unitsText =
    processedUnits != null && totalUnits != null
      ? `${processedUnits.toLocaleString()} / ${totalUnits.toLocaleString()} ${
          unitLabel ?? ""
        }`.trim()
      : null;

  return {
    errorMessage,
    failureDescription,
    isActive,
    isFailed,
    isPartial,
    label,
    progressPercent,
    title:
      isFailed && errorMessage
        ? errorMessage
        : isPartial && failureDescription
          ? failureDescription
          : label,
    unitsText,
    shouldRender:
      isActive || isFailed || isPartial || progressPercent != null || Boolean(phaseMessage || phase),
  };
}

export function DocumentProgressCell({ doc }: { doc: Document }) {
  const progress = documentProgress(doc);

  if (!progress.shouldRender) {
    return <span className="text-muted-foreground">-</span>;
  }

  return (
    <div className="space-y-1" title={progress.title}>
      <div className="flex items-center justify-between gap-2 text-xs">
        <span
          className={cn(
            "truncate",
            progress.isFailed
              ? "text-destructive"
              : progress.isPartial
                ? "text-warning"
                : "text-muted-foreground"
          )}
        >
          {progress.label}
          {progress.unitsText ? ` - ${progress.unitsText}` : ""}
        </span>
        {progress.progressPercent != null && (
          <span className="tabular-nums text-muted-foreground">
            {Math.round(progress.progressPercent)}%
          </span>
        )}
      </div>
      {!progress.isFailed && !progress.isPartial && (
        <Progress
          value={progress.progressPercent ?? undefined}
          className="h-1.5"
          aria-label={`Processing progress for ${doc.filename}`}
        />
      )}
    </div>
  );
}
