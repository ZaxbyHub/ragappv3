import { Link } from "react-router-dom";
import type { ActivityCompileOutcome, UploadActivity } from "@/lib/api/activity";

const OUTCOMES = {
  unknown: "Status unavailable",
  skipped: "Skipped",
  cancelled: "Cancelled",
  failed: "Failed",
  waiting: "Waiting",
  completed_without_article: "Completed without an article",
  available: "Article available",
} satisfies Record<ActivityCompileOutcome["state"], string>;

function displayTime(value: string) {
  const iso = value.includes("T") ? value : value.replace(" ", "T") + "Z";
  const instant = new Date(iso);
  return Number.isNaN(instant.valueOf()) ? null : instant.toLocaleString();
}

function age(value: string | null | undefined) {
  if (!value) return null;
  const iso = value.includes("T") ? value : value.replace(" ", "T") + "Z";
  const launched = Date.parse(iso);
  if (!Number.isFinite(launched)) return null;
  const elapsed = Math.max(0, Math.floor((Date.now() - launched) / 60_000));
  return elapsed < 1 ? "less than one minute" : `${elapsed} min`;
}

function Outcome({ label, outcome }: { label: string; outcome: ActivityCompileOutcome }) {
  return (
    <li>
      {label}: {OUTCOMES[outcome.state]}
      {outcome.state === "available" && outcome.url && (
        <> · <Link className="underline" to={outcome.url}>Open {label} article</Link></>
      )}
      {outcome.state === "skipped" && " · Review compile settings before trying again."}
      {outcome.state === "failed" && " · Check the compile job before retrying."}
      {outcome.state === "waiting" && " · Check Activity for progress."}
      {outcome.state === "completed_without_article" && " · Check the source document."}
    </li>
  );
}

export function UploadActivityTimeline({ details, documentId }: { details: UploadActivity; documentId?: string }) {
  const wiki = details.compile?.wiki;
  const kms = details.compile?.kms;
  const attempts = details.attempts ?? [];
  const leaseAge = age(details.lease_started_at);
  const nextRetry = details.next_retry_at && displayTime(details.next_retry_at);

  return (
    <details className="mt-1 text-xs text-muted-foreground">
      <summary className="cursor-pointer">Upload history</summary>
      {details.original_filename && <p>Original file {details.original_filename}</p>}
      {documentId && <p>File ID {documentId}</p>}
      {leaseAge && <p>Lease age {leaseAge}</p>}
      {nextRetry && <p>Next retry {nextRetry}</p>}
      {details.retry_ready_now && !nextRetry && <p>Ready to retry</p>}
      {attempts.length > 0 && (
        <ol className="list-decimal pl-4" aria-label="Ingestion attempts">
          {attempts.map((attempt) => (
            <li key={attempt.attempt_number}>
              Attempt {attempt.attempt_number} · {attempt.origin === "retry" ? "Manual retry" : "Upload"} · {attempt.original_filename} · {attempt.status}
              {displayTime(attempt.started_at) && <> · {displayTime(attempt.started_at)}</>}
            </li>
          ))}
        </ol>
      )}
      {details.attempts_partial && <p>Showing the most recent attempts.</p>}
      {(wiki || kms) && (
        <ul aria-label="Compile outcomes">
          {wiki && <Outcome label="Wiki" outcome={wiki} />}
          {kms && <Outcome label="KMS" outcome={kms} />}
        </ul>
      )}
    </details>
  );
}
