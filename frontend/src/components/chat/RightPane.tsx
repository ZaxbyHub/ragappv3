import { lazy, Suspense, useState, useMemo, useCallback, useEffect, useRef } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { FileText, Table, Code, ExternalLink, BookOpen, Layers, Loader2 } from "lucide-react";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { cn } from "@/lib/utils";
import {
  type Message,
  useChatStore,
  useLastCompletedAssistantSources,
  useLastCompletedAssistantWikiRefs,
  useLastCompletedAssistantKmsRefs,
  useLastCompletedAssistantCitationConfidence,
  useLastUserContent,
  useSourcesForSourceId,
  useCompletedAssistantMessageIdsKey,
  parseCompletedAssistantIds,
  useStreamingCandidateSources,
} from "@/stores/useChatStore";
import { useChatShellStore } from "@/stores/useChatShellStore";
import { getChunkContext, getDocumentRawBlob, getArtifactRawBlob, type ChunkContextResponse, type Source } from "@/lib/api";
import { reportCitationOpened } from "@/lib/api/onboarding";
import { buildEvidenceView, type EvidenceLocation } from "@/lib/evidence";
import { WikiCards } from "./WikiCards";
import { KMSCards } from "./KMSCards";
import { getRelevanceLabel, type ScoreType } from "@/lib/relevance";
import { EmptyState } from "@/components/EmptyState";

const PdfPreview = lazy(() => import("@/components/preview/PdfPreview"));

const ARTIFACT_MODALITIES = new Set(["image", "chart", "table", "equation", "code"]);

interface StructuredOutput {
  id: string;
  type: "code" | "table";
  title: string;
  content: string;
  size: number;
}

/**
 * Escape regex special characters in a string
 */
function escapeRegex(str: string): string {
  return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

// Issue #1254 (U-03): English stopwords never highlight in Preview.
const HIGHLIGHT_STOPWORDS: ReadonlySet<string> = new Set([
  "the", "a", "an", "and", "or", "but", "is", "are", "was", "were", "be",
  "been", "of", "to", "in", "on", "at", "for", "by", "with", "from", "as",
  "it", "its", "this", "that", "these", "those", "what", "which", "who",
  "how", "why", "when", "where", "does", "do", "did", "can", "could",
  "should", "would", "will", "about", "into", "than", "then", "there",
]);

/**
 * Highlight query terms in text by wrapping matches in <mark> elements
 */
function highlightQueryTerms(text: string, query: string): React.ReactNode[] {
  if (!query.trim()) {
    return [text];
  }

  // Issue #1254 (U-03): trim edge punctuation (internal punctuation such as
  // "C++" or "config.json" is kept), drop short tokens without a digit and
  // stopwords, and de-duplicate case-insensitively.
  const seen = new Set<string>();
  const rawTerms = query
    .split(/\s+/)
    .map((term) => term.replace(/^["'([]+/, "").replace(/[?!.,;:"')\]]+$/, ""))
    .filter((term) => term.length >= 3 || /\d/.test(term))
    .filter((term) => term.length > 0 && !HIGHLIGHT_STOPWORDS.has(term.toLowerCase()))
    .filter((term) => {
      const key = term.toLowerCase();
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  // Only the RegExp needs escaped terms; the split-part equality test must
  // compare against the RAW terms, or punctuation-bearing matches ("C++",
  // "config.json") render as plain text instead of marks.
  const terms = rawTerms.map((term) => escapeRegex(term));

  if (terms.length === 0) {
    return [text];
  }

  // Whole-word matches only: no letter, digit or underscore may touch a match.
  const pattern = new RegExp(
    `(?<![\\p{L}\\p{N}_])(${terms.join("|")})(?![\\p{L}\\p{N}_])`,
    "giu",
  );
  const parts = text.split(pattern);

  return parts.map((part, index) => {
    if (rawTerms.some((term) => part.toLowerCase() === term.toLowerCase())) {
      return (
        <mark
          key={index}
          className="bg-warning/20 rounded-sm px-0.5"
          aria-label={`Search match: ${part}`}
        >
          {part}
        </mark>
      );
    }
    return part;
  });
}

/**
 * Extract structured outputs (code blocks and tables) from assistant messages
 */
function extractStructuredOutputs(messages: Message[]): StructuredOutput[] {
  const outputs: StructuredOutput[] = [];

  for (const message of messages) {
    if (message.role !== "assistant") continue;

    const content = message.content;
    if (!content) continue;

    // Structural ids (issue #689 / T1-13-K-09): ids derive from message
    // identity + the push ordinal (`outputs.length`), never from content —
    // two blocks sharing their first 20 non-whitespace characters must not
    // collide as React keys, and a message's terminated table plus trailing
    // unterminated table must not either (implementation-review Finding 1).

    // Extract code blocks (```...```)
    const codeBlockRegex = /```(?:(\w+)?\n)?([\s\S]*?)```/g;
    let codeMatch;
    while ((codeMatch = codeBlockRegex.exec(content)) !== null) {
      const language = codeMatch[1] || "";
      const codeContent = codeMatch[2].trim();
      const lines = codeContent.split("\n");
      const firstLine = lines[0] || "Code Block";
      const title = language
        ? `${language.charAt(0).toUpperCase() + language.slice(1)} Block`
        : firstLine.length > 30
          ? firstLine.slice(0, 30) + "..."
          : firstLine;

      const id = `code-${message.id}-${outputs.length}`;

      outputs.push({
        id,
        type: "code",
        title: title || "Code Block",
        content: codeContent,
        size: lines.length,
      });
    }

    // Extract markdown tables (lines starting with |)
    const lines = content.split("\n");
    let inTable = false;
    let tableStart = 0;

    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      const isTableLine = line.startsWith("|");

      if (isTableLine && !inTable) {
        inTable = true;
        tableStart = i;
      } else if (!isTableLine && inTable) {
        // Table ended
        const tableLines = lines.slice(tableStart, i);
        // Filter out separator lines (like |---|---|)
        const contentLines = tableLines.filter(
          (l) => !/^\|[-:|\s]+\|$/.test(l.trim())
        );
        const tableContent = tableLines.join("\n");
        const firstDataLine = contentLines[0] || "";
        const cells = firstDataLine
          .split("|")
          .filter((c) => c.trim())
          .map((c) => c.trim());
        const title =
          cells.slice(0, 2).join(" | ").slice(0, 40) || "Table";

        // Generate a simple hash-based ID
        const id = `table-${message.id}-${outputs.length}`;

        outputs.push({
          id,
          type: "table",
          title: title.length > 40 ? title.slice(0, 40) + "..." : title,
          content: tableContent,
          size: contentLines.length,
        });

        inTable = false;
      }
    }

    // Handle table that goes to end of content
    if (inTable) {
      const tableLines = lines.slice(tableStart);
      const contentLines = tableLines.filter(
        (l) => !/^\|[-:|\s]+\|$/.test(l.trim())
      );
      const tableContent = tableLines.join("\n");
      const firstDataLine = contentLines[0] || "";
      const cells = firstDataLine
        .split("|")
        .filter((c) => c.trim())
        .map((c) => c.trim());
      const title =
        cells.slice(0, 2).join(" | ").slice(0, 40) || "Table";

      // Final unterminated table: `outputs.length` is distinct from every
      // id minted above (each push consumes one length), so a terminated
      // table earlier in the message cannot collide with this one.
      const id = `table-${message.id}-${outputs.length}`;

      outputs.push({
        id,
        type: "table",
        title: title.length > 40 ? title.slice(0, 40) + "..." : title,
        content: tableContent,
        size: contentLines.length,
      });
    }
  }

  return outputs;
}

interface SourceListItemProps {
  source: Source;
  index: number;
  isSelected: boolean;
  scoreType?: ScoreType;
  onClick: () => void;
}

function SourceListItem({
  source,
  index,
  isSelected,
  scoreType,
  onClick,
}: SourceListItemProps) {
  const isSynthesized = Boolean(
    (source.metadata as Record<string, unknown> | undefined)?.synthesized
  );
  // Null for the uncalibrated per-source "fts" kind (issue #1070) — the
  // relevance row below is suppressed rather than guessed.
  const relevance =
    !isSynthesized && source.score !== undefined
      ? getRelevanceLabel(source.score, scoreType)
      : null;

  return (
    <button
      id={`evidence-source-${source.id}`}
      onClick={onClick}
      className={cn(
        "w-full text-left p-3 rounded-sm border transition-all",
        "hover:bg-accent/50 hover:border-accent",
        isSelected
          ? "bg-primary/10 border-primary/50"
          : "bg-card border-border"
      )}
    >
      <div className="flex items-start gap-3">
        <div
          className="shrink-0 min-w-6 h-6 px-1 rounded-full bg-primary flex items-center justify-center text-xs font-medium text-primary-foreground"
          aria-label={`Source label ${
            source.source_label && source.source_label.trim()
              ? source.source_label
              : `S${index + 1}`
          }`}
        >
          {source.source_label && source.source_label.trim()
            ? source.source_label
            : `S${index + 1}`}
        </div>
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2">
            <FileText className="h-3.5 w-3.5 text-muted-foreground shrink-0" />
            <span className="text-sm font-medium truncate" title={source.filename}>
              {source.filename}
            </span>
          </div>
          {source.section && (
            <div className="text-[11px] text-muted-foreground mt-0.5 truncate">
              <span className="font-medium">§</span> {source.section}
            </div>
          )}
          <div className="flex items-center gap-1 mt-0.5">
            {source.modality && ARTIFACT_MODALITIES.has(source.modality) && (
                <span
                  className="shrink-0 rounded-sm bg-muted px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-muted-foreground"
                  aria-label={`modality: ${source.modality}`}
                >
                  {source.modality}
                </span>
              )}
            {source.vision_status && source.vision_status !== "used" && (
              <span
                className="shrink-0 rounded-sm bg-warning/15 px-1.5 py-0.5 text-[10px] font-medium text-warning"
                aria-label={`vision status: ${source.vision_status}`}
              >
                proxy
              </span>
            )}
          </div>
          {source.snippet && (
            <div className="text-xs text-muted-foreground mt-0.5 line-clamp-2">
              {source.snippet}
            </div>
          )}
          {relevance && (
            <div className={cn("text-xs mt-1", relevance.color)}>
              {relevance.text}
            </div>
          )}
        </div>
      </div>
    </button>
  );
}

/**
 * Locate the first literal (whitespace-normalized) occurrence of the snippet
 * within the expanded context text. Returns [start, end] character offsets, or
 * null when the snippet is absent or not found — an expected outcome when the
 * loaded context is a parent window that only partially covers the chunk.
 */
function findSupportSpanRange(
  contextText: string,
  snippet: string | undefined
): [number, number] | null {
  if (!snippet || !snippet.trim()) return null;
  const tokens = snippet.trim().split(/\s+/).map((token) => escapeRegex(token));
  if (tokens.length === 0) return null;
  const pattern = new RegExp(tokens.join("\\s+"));
  const match = pattern.exec(contextText);
  if (!match) return null;
  return [match.index, match.index + match[0].length];
}

/**
 * Human-readable one-liner for an evidence location ("Page 4" / section /
 * artifact description / honest "Location unavailable").
 */
function describeEvidenceLocation(location: EvidenceLocation): string {
  if (location.kind === "pdf-page") return `Page ${location.pageNumber}`;
  if (location.kind === "section") return location.section ?? "Section";
  if (location.kind === "artifact") return location.description ?? "Artifact";
  return "Location unavailable";
}

interface SourcePreviewProps {
  source: Source;
  query: string;
  onJumpToAnswer: () => void;
}

function SourcePreview({ source, query, onJumpToAnswer }: SourcePreviewProps) {
  const [chunkContext, setChunkContext] = useState<ChunkContextResponse | null>(null);
  const [isLoadingContext, setIsLoadingContext] = useState(false);
  const [contextError, setContextError] = useState<string | null>(null);
  // Bumping this token re-runs the context effect (Retry re-fetches ONLY the
  // chunk-context path; artifact/document affordances own their own retries).
  const [contextRetryToken, setContextRetryToken] = useState<number>(0);
  const [documentPreview, setDocumentPreview] = useState<{
    url: string;
    isPdf: boolean;
    filename: string;
  } | null>(null);
  const [isLoadingDocument, setIsLoadingDocument] = useState(false);
  const [documentError, setDocumentError] = useState<string | null>(null);
  const documentAbortRef = useRef<AbortController | null>(null);
  // Raster artifact preview (image/chart) fetched via the opaque asset
  // endpoint by artifact_id — never path/base64 on the wire.
  const [artifactPreview, setArtifactPreview] = useState<string | null>(null);
  const [artifactError, setArtifactError] = useState<string | null>(null);
  const artifactAbortRef = useRef<AbortController | null>(null);
  const previewContent = chunkContext?.context_text || source.snippet || "";
  // Issue #718: chunk-context neighbor window — the chunks immediately
  // before/after the matched one, when the payload carries them. Neighbors
  // whose text is already inside the loaded context (e.g. the parent-window
  // payload typically spans them) are suppressed so the pane never shows
  // the same passage twice (issue #718 review F-001).
  const inContext = (text: string) => previewContent.includes(text);
  const neighborBefore = (chunkContext?.before ?? []).filter(
    (text) => !inContext(text)
  );
  const neighborAfter = (chunkContext?.after ?? []).filter(
    (text) => !inContext(text)
  );
  const highlightedContent = useMemo(
    () => highlightQueryTerms(previewContent, query),
    [previewContent, query]
  );
  // Support-span target (CHAT-UX-02): only meaningful against LOADED context —
  // while loading (or after a fetch failure) there is nothing to locate in.
  const contextText = chunkContext?.context_text;
  const supportSpanRange = useMemo<[number, number] | null>(
    () => (contextText ? findSupportSpanRange(contextText, source.snippet) : null),
    [contextText, source.snippet]
  );
  // Synthesized sources are LLM-condensed summaries, not concrete documents:
  // no backing file to open, no chunk row to fetch context for, and no
  // meaningful single-document relevance score.
  const isSynthesized = Boolean(
    (source.metadata as Record<string, unknown> | undefined)?.synthesized
  );
  const sourceFileId = isSynthesized ? undefined : source.file_id;
  // Raster artifacts (image/chart) render via the opaque asset endpoint;
  // table/equation/code stay as safe text previews (no asset round-trip).
  const isRasterArtifact =
    (source.modality === "image" || source.modality === "chart") &&
    Boolean(source.artifact_id);
  const sourcePageNumber =
    typeof source.page_number === "number"
      ? source.page_number
      : typeof source.metadata?.page_number === "number"
        ? source.metadata.page_number
        : null;
  const evidenceView = buildEvidenceView(
    source,
    contextError
      ? { state: "unavailable", unavailableReason: "context-unavailable" }
      : undefined
  );
  // Null-guarded relevance (issue #1070): the uncalibrated per-source "fts"
  // kind yields NO label — the renderer must not dereference .color/.text on
  // it. Synthesized sources never carry a meaningful score either.
  const selectedRelevance =
    !isSynthesized && source.score !== undefined && source.score_type
      ? getRelevanceLabel(source.score, source.score_type)
      : null;

  useEffect(() => {
    let cancelled = false;

    setChunkContext(null);
    setContextError(null);
    // Issue #689 (T1-13-S2-07): every selection change — including the ones
    // that skip the fetch below — must clear a spinner left over from the
    // previously selected source's pending context fetch.
    setIsLoadingContext(false);
    if (!source.id) return;
    // Synthesized sources have no real chunk row — skip the context fetch.
    if (isSynthesized) return;

    setIsLoadingContext(true);
    getChunkContext(source.id)
      .then((context) => {
        if (!cancelled) setChunkContext(context);
      })
      .catch((err) => {
        if (!cancelled) {
          setContextError(err instanceof Error ? err.message : "Could not load source context");
        }
      })
      .finally(() => {
        if (!cancelled) setIsLoadingContext(false);
      });

    return () => {
      cancelled = true;
    };
  }, [source.id, isSynthesized, contextRetryToken]);

  useEffect(() => {
    setDocumentError(null);
    setIsLoadingDocument(false);
    documentAbortRef.current?.abort();
    documentAbortRef.current = null;
    setDocumentPreview((current) => {
      if (current) URL.revokeObjectURL(current.url);
      return null;
    });
  }, [source.id]);

  useEffect(() => {
    return () => {
      documentAbortRef.current?.abort();
      if (documentPreview) URL.revokeObjectURL(documentPreview.url);
    };
  }, [documentPreview]);

  useEffect(() => {
    artifactAbortRef.current?.abort();
    artifactAbortRef.current = null;
    // The previous effect instance's cleanup already revoked the URL it
    // created (if any); this reset only clears the state reference.
    setArtifactPreview(null);
    setArtifactError(null);
    if (!isRasterArtifact || isSynthesized) return;

    const controller = new AbortController();
    artifactAbortRef.current = controller;
    // URL created by THIS effect instance — revoked exactly once by the
    // cleanup below (rerun or unmount), never by the body reset above.
    let createdUrl: string | null = null;
    let revoked = false;
    getArtifactRawBlob(source.artifact_id!, controller.signal)
      .then((blob) => {
        if (controller.signal.aborted || artifactAbortRef.current !== controller) return;
        // Blocked/missing assets degrade to the proxy-only text preview
        // rather than breaking the pane: only treat a real HTTP failure as
        // an error, and fall back to the textual description otherwise.
        createdUrl = URL.createObjectURL(blob);
        setArtifactPreview(createdUrl);
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setArtifactError("Asset unavailable; showing text preview only.");
      });

    return () => {
      controller.abort();
      if (createdUrl !== null && !revoked) {
        revoked = true;
        URL.revokeObjectURL(createdUrl);
      }
    };
  }, [source.id, source.artifact_id, isRasterArtifact, isSynthesized]);

  const handleOpenDocument = useCallback(async () => {
    if (!sourceFileId) return;

    documentAbortRef.current?.abort();
    const controller = new AbortController();
    documentAbortRef.current = controller;
    setIsLoadingDocument(true);
    setDocumentError(null);

    try {
      const blob = await getDocumentRawBlob(sourceFileId, controller.signal);
      if (controller.signal.aborted || documentAbortRef.current !== controller) return;
      const nextUrl = URL.createObjectURL(blob);
      const contentType = blob.type.toLowerCase();
      const isPdf =
        contentType.includes("pdf") || source.filename.toLowerCase().endsWith(".pdf");
      setDocumentPreview((current) => {
        if (current) URL.revokeObjectURL(current.url);
        return { url: nextUrl, isPdf, filename: source.filename };
      });
    } catch (err) {
      if (controller.signal.aborted) return;
      setDocumentError(
        err instanceof Error ? err.message : "Could not open original document"
      );
    } finally {
      if (!controller.signal.aborted) {
        setIsLoadingDocument(false);
        documentAbortRef.current = null;
      }
    }
  }, [source.filename, sourceFileId]);

  return (
    <div className="flex flex-col h-full min-h-0 gap-4">
      <div className="flex flex-col justify-start items-start gap-2 shrink-0">
        <div className="flex items-center gap-2">
          <FileText className="h-4 w-4 text-primary" />
          <h3 className="font-semibold">{source.filename}</h3>
        </div>
        <div className="flex items-center gap-1">
          {sourceFileId && (
            <Button
              variant="outline"
              size="sm"
              onClick={handleOpenDocument}
              disabled={isLoadingDocument}
            >
              {isLoadingDocument ? (
                <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" />
              ) : (
                <FileText className="h-3.5 w-3.5 mr-1" />
              )}
              Open document
            </Button>
          )}
          <Button variant="ghost" size="sm" onClick={onJumpToAnswer}>
            <ExternalLink className="h-3.5 w-3.5 mr-1" />
            Jump to answer
          </Button>
        </div>
        <div className="text-xs text-muted-foreground" aria-label="Evidence location">
          {describeEvidenceLocation(evidenceView.location)}
        </div>
      </div>

      {(source.snippet || chunkContext?.context_source || isLoadingContext || contextError || documentError) && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground shrink-0">
          {isLoadingContext && (
            <span className="inline-flex items-center gap-1">
              <Loader2 className="h-3 w-3 animate-spin" />
              Loading context
            </span>
          )}
          {chunkContext?.context_source && (
            <span className="rounded border border-border px-1.5 py-0.5">
              {chunkContext.context_source === "parent_window" ? "Document context" : "Chunk context"}
            </span>
          )}
          {evidenceView.availability.state === "unavailable" && (
            <>
              <span className="text-warning" role="status">
                Showing saved excerpt — original context unavailable
              </span>
              <Button
                variant="outline"
                size="sm"
                className="h-6 px-2 text-xs"
                onClick={() => setContextRetryToken((token) => token + 1)}
              >
                Retry
              </Button>
            </>
          )}
          {documentError && (
            <span className="text-warning">{documentError}</span>
          )}
          {source.snippet && contextText && !supportSpanRange && (
            <span className="min-w-0 flex-1 truncate italic">
              {source.snippet}
            </span>
          )}
        </div>
      )}

      {selectedRelevance && (
        <div className="flex items-center gap-2 text-sm shrink-0">
          <span className="text-muted-foreground">Relevance:</span>
          <span className={selectedRelevance.color}>
            {selectedRelevance.text}
          </span>
        </div>
      )}

      {documentPreview ? (
        <div className="flex-1 min-h-0">
          <Suspense
            fallback={
              <div className="flex h-full items-center justify-center rounded-md border text-sm text-muted-foreground">
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                Loading viewer
              </div>
            }
          >
            <PdfPreview
              blobUrl={documentPreview.url}
              filename={documentPreview.filename}
              isPdf={documentPreview.isPdf}
              pageNumber={sourcePageNumber}
            />
          </Suspense>
        </div>
      ) : artifactPreview ? (
        <div className="flex-1 min-h-0 flex items-center justify-center rounded-sm border p-4 bg-card">
          <img
            src={artifactPreview}
            alt={source.description ?? `${source.modality} artifact`}
            className="max-h-full max-w-full object-contain rounded-sm"
          />
        </div>
      ) : (
        <ScrollArea className="flex-1 min-h-0 rounded-sm border p-4">
          <div className="text-sm leading-relaxed whitespace-pre-wrap">
            {artifactError && (
              <span className="text-warning">{artifactError}</span>
            )}
            {neighborBefore.length > 0 && (
              <div
                className="mb-3 border-l-2 border-border pl-3"
                aria-label="Preceding context"
              >
                {neighborBefore.map((text, index) => (
                  <p
                    key={`chunk-before-${index}`}
                    className="text-xs text-muted-foreground whitespace-pre-wrap"
                  >
                    {text}
                  </p>
                ))}
              </div>
            )}
            {previewContent ? (
              supportSpanRange ? (
                <>
                  {highlightQueryTerms(previewContent.slice(0, supportSpanRange[0]), query)}
                  <mark
                    data-support-span
                    className="bg-primary/20 rounded-sm px-0.5"
                    aria-label="Supporting passage"
                  >
                    {previewContent.slice(supportSpanRange[0], supportSpanRange[1])}
                  </mark>
                  {highlightQueryTerms(previewContent.slice(supportSpanRange[1]), query)}
                </>
              ) : (
                <>
                  {highlightedContent}
                  {contextText && (
                    <p className="mt-3 text-xs italic text-muted-foreground" role="note">
                      Supporting passage not located in expanded context.
                    </p>
                  )}
                </>
              )
            ) : (
              !artifactError && "No preview content available."
            )}
            {neighborAfter.length > 0 && (
              <div
                className="mt-3 border-l-2 border-border pl-3"
                aria-label="Following context"
              >
                {neighborAfter.map((text, index) => (
                  <p
                    key={`chunk-after-${index}`}
                    className="text-xs text-muted-foreground whitespace-pre-wrap"
                  >
                    {text}
                  </p>
                ))}
              </div>
            )}
          </div>
        </ScrollArea>
      )}
    </div>
  );
}

interface StructuredOutputItemProps {
  output: StructuredOutput;
}

function StructuredOutputItem({ output }: StructuredOutputItemProps) {
  const Icon = output.type === "code" ? Code : Table;
  const label = output.type === "code" ? "Code" : "Table";

  return (
    <div className="p-3 rounded-sm border bg-card hover:bg-accent/50 transition-colors">
      <div className="flex items-center gap-2 mb-2">
        <Icon className="h-4 w-4 text-primary" />
        <span className="text-xs font-medium text-muted-foreground uppercase">
          {label}
        </span>
      </div>
      <div className="font-medium text-sm truncate">{output.title}</div>
      <div className="text-xs text-muted-foreground mt-1">
        {output.size} {output.type === "code" ? "lines" : "rows"}
      </div>
    </div>
  );
}

export function RightPane() {
  // Granular subscriptions — explicitly avoid useChatMessages() so streaming
  // token growth on the active assistant message does NOT re-render this
  // component or rerun the structured-output extraction. Each selector below
  // ignores the streaming message and recomputes only when its own slice
  // changes.
  const lastCompletedSources = useLastCompletedAssistantSources();
  const lastCompletedWikiRefs = useLastCompletedAssistantWikiRefs();
  const lastCompletedKmsRefs = useLastCompletedAssistantKmsRefs();
  // Issue #965: the pane renders the same WikiCards/KMSCards components the
  // assistant message does, so cited evidence cards here get the same
  // "Support NN%" chip from the done payload's per-label scores.
  const lastCompletedCitationConfidence = useLastCompletedAssistantCitationConfidence();
  const query = useLastUserContent();
  const completedAssistantIdsKey = useCompletedAssistantMessageIdsKey();
  // Streaming-only candidate preview (issue #508): the versioned evidence SSE
  // event delivers retrieved-but-not-yet-cited sources mid-stream. Reference-
  // stable, so this never re-renders the pane on token growth.
  const candidateSources = useStreamingCandidateSources();
  const { selectedEvidenceSource, setSelectedEvidenceSource, activeRightTab, setActiveRightTab, selectedEvidenceMessageId } = useChatShellStore();
  const sourcesForSelected = useSourcesForSourceId(
    selectedEvidenceSource?.id,
    selectedEvidenceMessageId
  );
  const [selectedSource, setSelectedSource] = useState<Source | null>(null);
  const [activeTab, setActiveTab] = useState<string>("sources");

  // Sync with store - when selectedEvidenceSource changes, update local state and switch to evidence tab
  useEffect(() => {
    if (selectedEvidenceSource) {
      setSelectedSource(selectedEvidenceSource);
    } else {
      // Session switches reset the store selection; without this the local
      // selection (and the preview rendering it) would outlive the session
      // it came from.
      setSelectedSource(null);
    }
  }, [selectedEvidenceSource]);

  // Sync active tab with store
  useEffect(() => {
    if (activeRightTab === "evidence") {
      setActiveTab("sources");
    } else if (activeRightTab === "preview") {
      setActiveTab("preview");
    } else if (activeRightTab === "wiki") {
      setActiveTab("wiki");
    }
  }, [activeRightTab]);

  // Sources to show: the parent message of the clicked citation when one is
  // selected, otherwise the most recent completed assistant message's sources.
  const sources = useMemo<Source[]>(() => {
    const list = selectedEvidenceSource ? sourcesForSelected : lastCompletedSources;
    if (!list) return [];
    return list.filter((s): s is Source => s != null);
  }, [selectedEvidenceSource, sourcesForSelected, lastCompletedSources]);

  // Extract structured outputs only from completed assistant messages.
  // Reading messagesById outside the React reactive system here is safe
  // because the dependency list (completedAssistantIds) already triggers
  // recompute when a message completes, and structured outputs are
  // exclusively derived from finished content.
  const structuredOutputs = useMemo(() => {
    const store = useChatStore.getState();
    const ids = parseCompletedAssistantIds(completedAssistantIdsKey);
    const completedMessages: Message[] = ids
      .map((id) => store.messagesById[id])
      .filter((m): m is Message => Boolean(m));
    return extractStructuredOutputs(completedMessages);
  }, [completedAssistantIdsKey]);

  const sourcesScrollRef = useRef<HTMLDivElement>(null);
  const shouldVirtualizeSources = sources.length > 20;

  const sourcesVirtualizer = useVirtualizer({
    count: sources.length,
    getScrollElement: () => shouldVirtualizeSources ? sourcesScrollRef.current : null,
    estimateSize: () => 80,
    overscan: 5,
    measureElement: (el) => el?.getBoundingClientRect().height ?? 0,
  });

  // Scroll the selected source into view when it changes. This makes the
  // inline citation pill (in the chat transcript) jump the user directly to
  // the matching source card here in the right pane.
  // - For the non-virtualized path (<=20 sources) every card is in the DOM,
  //   so `scrollIntoView` works directly.
  // - For the virtualized path (>20 sources) the target row may not be
  //   rendered yet, so tell the virtualizer to scroll to its index first.
  //   The virtualizer will then mount the row, at which point a second
  //   `scrollIntoView` fine-tunes the final position.
  useEffect(() => {
    if (!selectedEvidenceSource) return;
    const idx = sources.findIndex((s) => s.id === selectedEvidenceSource.id);
    const scrollToElement = () => {
      const el = document.getElementById(`evidence-source-${selectedEvidenceSource.id}`);
      if (el) el.scrollIntoView({ block: "nearest", behavior: "smooth" });
    };
    if (shouldVirtualizeSources && idx >= 0) {
      sourcesVirtualizer.scrollToIndex(idx, { align: "center" });
      const raf = requestAnimationFrame(scrollToElement);
      return () => cancelAnimationFrame(raf);
    }
    const timeout = setTimeout(scrollToElement, 0);
    return () => clearTimeout(timeout);
  }, [selectedEvidenceSource, sources, shouldVirtualizeSources, sourcesVirtualizer]);

  const handleSourceClick = useCallback((source: Source) => {
    setSelectedSource(source);
    setSelectedEvidenceSource(source);
    setActiveTab("preview");
    setActiveRightTab("preview");
    // Issue #782: first-run milestone — the user opened a citation (the
    // evidence-pane list is a second entry point beside AssistantMessage's
    // funnel; the client-side once-guard keeps this to one POST).
    void reportCitationOpened();
  }, [setSelectedEvidenceSource, setActiveRightTab]);

  const handleJumpToAnswer = useCallback(() => {
    // Dispatch custom event for the transcript pane to handle. The message
    // anchor is null when the selection came from the pane's own list — the
    // transcript falls back to its legacy first-match scan in that case.
    if (selectedSource) {
      window.dispatchEvent(
        new CustomEvent("evidence:jump-to-answer", {
          detail: {
            sourceId: selectedSource.id,
            messageId: selectedEvidenceMessageId ?? null,
          },
        })
      );
    }
  }, [selectedSource, selectedEvidenceMessageId]);

  const hasSources = sources.length > 0;
  // Empty candidate lists stay hidden (no heading flicker); absent field
  // (old backend) never shows the section at all.
  const hasCandidates = (candidateSources?.length ?? 0) > 0;
  const hasStructuredOutputs = structuredOutputs.length > 0;
  const hasWikiRefs = (lastCompletedWikiRefs?.length ?? 0) > 0;
  const hasKmsRefs = (lastCompletedKmsRefs?.length ?? 0) > 0;
  const tabCount = 3 + (hasWikiRefs ? 1 : 0) + (hasKmsRefs ? 1 : 0);
  const tabsGridCols =
    tabCount >= 5 ? "grid-cols-5" : tabCount === 4 ? "grid-cols-4" : "grid-cols-3";

  return (
    <div className="flex h-full flex-col shrink-0 min-w-0">
      <div className="mb-4 flex items-center justify-between">
        <h2 className="text-sm font-semibold text-muted-foreground uppercase tracking-wide">
          Evidence
        </h2>
      </div>

      <Tabs
        value={activeTab}
        onValueChange={setActiveTab}
        className="flex-1 flex flex-col min-h-0 w-full"
      >
        <TabsList className={`grid w-full shrink-0 ${tabsGridCols}`}>
          <TabsTrigger value="sources" className="text-xs flex items-center gap-1.5">
            Sources
            {hasSources && (
              <span className="text-[11px]">
                ({sources.length})
              </span>
            )}
          </TabsTrigger>
          <TabsTrigger value="preview" disabled={!selectedSource} className="text-xs flex items-center gap-1.5">
            Preview
          </TabsTrigger>
          <TabsTrigger value="extracted" disabled={!hasStructuredOutputs} className="text-xs flex items-center gap-1.5">
            Extracted
            {hasStructuredOutputs && (
              <span className="text-[11px]">
                ({structuredOutputs.length})
              </span>
            )}
          </TabsTrigger>
          {hasWikiRefs && (
            <TabsTrigger value="wiki" className="text-xs flex items-center gap-1.5">
              Wiki
              <span className="text-[11px]">
                ({lastCompletedWikiRefs!.length})
              </span>
            </TabsTrigger>
          )}
          {hasKmsRefs && (
            <TabsTrigger value="kms">
              Knowledge
              <span className="ml-1.5 text-xs">
                ({lastCompletedKmsRefs!.length})
              </span>
            </TabsTrigger>
          )}
        </TabsList>

        <TabsContent value="sources" className="flex-1 min-h-0 mt-4 shrink-0">
          {!hasSources && !hasCandidates ? (
            <div className="flex-1 min-w-[320px]">
              <EmptyState
                icon={BookOpen}
                title="No sources yet"
                description="Send a message to see retrieved sources."
              />
            </div>
          ) : (
            <div className="flex h-full flex-col min-h-0 gap-4">
              <div className="flex-1 min-h-0">
                {shouldVirtualizeSources ? (
                  // #868: the sizing div carries the list role — its DIRECT
                  // children are the per-item wrappers, so the ownership
                  // chain stays intact (each wrapper is a listitem).
                  <div
                    ref={sourcesScrollRef}
                    className="h-full overflow-y-auto w-full min-w-[320px]"
                  >
                    <div
                      style={{ height: sourcesVirtualizer.getTotalSize(), position: 'relative' }}
                      role="list"
                      aria-label="Sources list"
                    >
                      {sourcesVirtualizer.getVirtualItems().map((virtualItem) => {
                        const source = sources[virtualItem.index];
                        return (
                          <div
                            key={source.id}
                            data-index={virtualItem.index}
                            role="listitem"
                            ref={sourcesVirtualizer.measureElement}
                            style={{
                              position: 'absolute',
                              top: virtualItem.start,
                              left: 0,
                              width: '100%',
                              paddingTop: '0.5rem',
                            }}
                          >
                            <SourceListItem
                              source={source}
                              index={virtualItem.index}
                              isSelected={selectedSource?.id === source.id || selectedEvidenceSource?.id === source.id}
                              scoreType={source.score_type}
                              onClick={() => handleSourceClick(source)}
                            />
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ) : (
                  // Issue #1256 (U-04): a plain scroller like the virtualized
                  // branch's. Radix ScrollArea's `display: table` viewport
                  // child grew to the widest filename, so `truncate` never
                  // engaged and cards overflowed the pane. Every list item is
                  // a native button, so the scroller needs no tabIndex for
                  // axe scrollable-region-focusable (same as the virtualized
                  // branch).
                  <div className="h-full w-full min-w-0 overflow-y-auto">
                    {/* #868: explicit list semantics on the non-virtualized
                        Sources variant — each SourceListItem (a native
                        button) sits in a listitem wrapper. */}
                    <div className="space-y-2" role="list" aria-label="Sources list">
                      {sources.map((source, index) => (
                        <div role="listitem" key={source.id}>
                          <SourceListItem
                            source={source}
                            index={index}
                            isSelected={selectedSource?.id === source.id || selectedEvidenceSource?.id === source.id}
                            scoreType={source.score_type}
                            onClick={() => handleSourceClick(source)}
                          />
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
              {hasCandidates && (
                <div className="shrink-0 min-w-[320px]" data-testid="evidence-candidates">
                  <h3 className="text-xs font-semibold text-muted-foreground uppercase tracking-wide mb-2">
                    Retrieved — not yet cited
                  </h3>
                  {/* #868: same list semantics for the candidates block. */}
                  <div className="space-y-2" role="list" aria-label="Retrieved — not yet cited">
                    {candidateSources!.map((source, index) => (
                      <div role="listitem" key={source.id}>
                        <SourceListItem
                          source={source}
                          index={index}
                          isSelected={selectedSource?.id === source.id || selectedEvidenceSource?.id === source.id}
                          scoreType={source.score_type}
                          onClick={() => handleSourceClick(source)}
                        />
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}
        </TabsContent>

        <TabsContent value="preview" className="flex-1 min-h-0 mt-4">
          {!selectedSource ? (
            <EmptyState
              icon={FileText}
              title="No preview available"
              description="Select a source to preview it here."
            />
          ) : (
            <SourcePreview
              source={selectedSource}
              query={query}
              onJumpToAnswer={handleJumpToAnswer}
            />
          )}
        </TabsContent>

        <TabsContent value="extracted" className="flex-1 min-h-0 mt-4">
          <ScrollArea className="h-full min-w-[320px]">
            {!hasStructuredOutputs ? (
              <EmptyState
                icon={Layers}
                title="Nothing extracted yet"
                description="Extracted content will appear here."
              />
            ) : (
              <div className="space-y-2">
                {structuredOutputs.map((output) => (
                  <StructuredOutputItem key={output.id} output={output} />
                ))}
              </div>
            )}
          </ScrollArea>
        </TabsContent>

        {hasWikiRefs && (
          <TabsContent value="wiki" className="flex-1 min-h-0 mt-4">
            <ScrollArea className="h-full min-w-[320px]">
              <div className="pr-4">
                <WikiCards
                  wikiRefs={lastCompletedWikiRefs!}
                  citationConfidence={lastCompletedCitationConfidence}
                />
              </div>
            </ScrollArea>
          </TabsContent>
        )}

        {hasKmsRefs && (
          <TabsContent value="kms" className="flex-1 min-h-0 mt-4">
            <ScrollArea className="h-full">
              <div className="pr-4">
                <KMSCards
                  kmsRefs={lastCompletedKmsRefs!}
                  citationConfidence={lastCompletedCitationConfidence}
                />
              </div>
            </ScrollArea>
          </TabsContent>
        )}
      </Tabs>
    </div>
  );
}

export default RightPane;

// Test seam (MermaidDiagramTestInternals precedent): lets the feedback-round
// id tests pin the exact structural-id derivation without rendering the pane.
export const RightPaneTestInternals = { extractStructuredOutputs };
