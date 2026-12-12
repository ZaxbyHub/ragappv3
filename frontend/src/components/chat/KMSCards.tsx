import { useState } from "react";
import { Library, ChevronDown, ChevronUp, ExternalLink } from "lucide-react";
import { cn } from "@/lib/utils";
import { appPath } from "@/lib/paths";
import type { KMSReference } from "@/lib/api";

interface KMSCardProps {
  kmsRef: KMSReference;
  /** Per-label support score from the done payload (issue #714); undefined = none. */
  supportScore?: number;
}

function KMSCard({ kmsRef, supportScore }: KMSCardProps) {
  const [expanded, setExpanded] = useState(false);
  const body = kmsRef.excerpt ?? kmsRef.summary ?? "";
  const isLong = body.length > 160;
  const display = expanded || !isLong ? body : body.slice(0, 160) + "…";
  const statusLabel = kmsRef.status === "draft" ? "Unreviewed" : kmsRef.status ?? "";

  const handleNavigate = () => {
    window.open(appPath(`/kms/${kmsRef.entry_id}`), "_blank", "noopener,noreferrer");
  };

  return (
    <div
      className={cn(
        "rounded-lg border border-success/30 bg-success/5 p-3 text-sm",
        "hover:border-success/50 hover:bg-success/10 transition-colors duration-150",
      )}
      role="article"
      aria-label={`Knowledge ${kmsRef.kms_label}: ${kmsRef.title}`}
      data-kms-label={kmsRef.kms_label}
    >
      <div className="flex items-start gap-2">
        <span
          className="shrink-0 inline-flex items-center justify-center min-w-6 h-5 px-1.5 rounded-full bg-success/20 text-success text-[10px] font-bold"
          aria-label={`Knowledge label ${kmsRef.kms_label}`}
        >
          {kmsRef.kms_label}
        </span>
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-1.5 flex-wrap text-xs text-foreground mb-1">
            <Library className="h-3 w-3 shrink-0" aria-hidden />
            <span className="font-semibold truncate">{kmsRef.title}</span>
            {kmsRef.source_type && (
              <>
                <span aria-hidden>·</span>
                <span className="capitalize">{kmsRef.source_type}</span>
              </>
            )}
            {statusLabel && (
              <>
                <span aria-hidden>·</span>
                <span className="capitalize">{statusLabel}</span>
              </>
            )}
            {supportScore != null && (
              <>
                <span aria-hidden>·</span>
                <span
                  title="Word overlap between the claim sentence and the cited evidence — a lexical measure, not a correctness probability"
                >
                  Support {Math.round(supportScore * 100)}%
                </span>
              </>
            )}
            <button
              type="button"
              onClick={handleNavigate}
              className="ml-auto -mr-1.5 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-sm text-foreground hover:underline focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
              aria-label={`Open knowledge entry ${kmsRef.title}`}
            >
              <ExternalLink className="h-2.5 w-2.5" aria-hidden />
            </button>
          </div>
          {body && (
            <>
              <p className="text-xs leading-relaxed text-foreground/90">{display}</p>
              {isLong && (
                <button
                  type="button"
                  onClick={() => setExpanded((v) => !v)}
                  className="mt-1 text-[10px] text-foreground hover:underline flex items-center gap-0.5"
                  aria-expanded={expanded}
                >
                  {expanded ? (
                    <>
                      <ChevronUp className="h-3 w-3" /> Less
                    </>
                  ) : (
                    <>
                      <ChevronDown className="h-3 w-3" /> More
                    </>
                  )}
                </button>
              )}
            </>
          )}
          {kmsRef.tags && kmsRef.tags.length > 0 && (
            <div className="mt-1 flex flex-wrap gap-1">
              {kmsRef.tags.map((tag) => (
                <span
                  key={tag}
                  className="inline-flex items-center px-1.5 py-0.5 rounded bg-success-subdued text-success-subdued-foreground text-[10px]"
                >
                  {tag}
                </span>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

interface KMSCardsProps {
  kmsRefs: KMSReference[];
  /** Per-label support scores from the done payload; key = kms_label (issue #714). */
  citationConfidence?: Record<string, number>;
}

export function KMSCards({ kmsRefs, citationConfidence }: KMSCardsProps) {
  if (!kmsRefs || kmsRefs.length === 0) return null;
  const sections = [
    { label: "Knowledge base:", entries: kmsRefs.filter((ref) => ref.status !== "draft") },
    { label: "Unreviewed entries", entries: kmsRefs.filter((ref) => ref.status === "draft") },
  ];
  return (
    <div className="mt-3 space-y-2" data-testid="kms-cards">
      {sections.filter(({ entries }) => entries.length > 0).map(({ label, entries }) => (
        <div key={label} role="group" aria-label={label} className="space-y-1.5">
          <div className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
            <Library className="h-3 w-3" aria-hidden />
            {label}
          </div>
          {entries.map((entry) => (
            <KMSCard
              key={entry.kms_label}
              kmsRef={entry}
              supportScore={citationConfidence?.[entry.kms_label]}
            />
          ))}
        </div>
      ))}
    </div>
  );
}

export { KMSCard };
