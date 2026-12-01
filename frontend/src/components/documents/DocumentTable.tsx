import { useEffect, useRef } from "react";
import { Link } from "react-router-dom";
import { useVirtualizer, type VirtualItem } from "@tanstack/react-virtual";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import { Trash2, Download, ArrowUp, ArrowDown } from "lucide-react";
import { cn } from "@/lib/utils";
import { FileIcon } from "@/lib/fileIcon";
import { formatFileSize, formatDate } from "@/lib/formatters";
import { StatusBadge } from "@/components/shared/StatusBadge";
import { DocumentProgressCell, documentProgress } from "./documentProgress";
import type {
  Document,
  DocumentWikiStatus,
  DocumentSortBy,
  SortOrder,
} from "@/lib/api";

// Shared immutable default for the optional wikiFetchFailedIds prop.
const EMPTY_WIKI_FETCH_FAILED_IDS: Set<string> = new Set();

interface DocumentTableProps {
  documents: Document[];
  selectedIds: Set<string>;
  /** Organize-level capability (vault write): row selection + wiki compile (issue #767). */
  canOrganizeDocuments: boolean;
  /** Admin-level capability (vault admin): destructive actions only (issue #767). */
  canMutateDocuments: boolean;
  filenameColWidth: number;
  onResizeMouseDown: (e: React.MouseEvent<HTMLDivElement>) => void;
  onResizeKeyDown: (e: React.KeyboardEvent<HTMLDivElement>) => void;
  onResizeTouchStart: (e: React.TouchEvent<HTMLDivElement>) => void;
  onSelectAll: (checked: boolean | "indeterminate") => void;
  onSelectOne: (docId: string, checked: boolean) => void;
  wikiStatusMap: Record<string, DocumentWikiStatus>;
  wikiFetchFailedIds?: Set<string>;
  compilingDocIds: Set<string>;
  onCompileDocument: (docId: string) => void;
  onDownload: (doc: Document) => void;
  onDelete: (docId: string, filename?: string) => void;
  sortBy: DocumentSortBy;
  sortOrder: SortOrder;
  onSort: (column: DocumentSortBy) => void;
}

function SortHeader({
  label,
  column,
  sortBy,
  sortOrder,
  onSort,
  className,
}: {
  label: string;
  column: DocumentSortBy;
  sortBy: DocumentSortBy;
  sortOrder: SortOrder;
  onSort: (column: DocumentSortBy) => void;
  className?: string;
}) {
  const active = sortBy === column;
  return (
    <th scope="col" className={cn("text-left p-4 font-medium flex-none", className)}>
      <button
        type="button"
        className="inline-flex items-center gap-1 hover:text-foreground"
        onClick={() => onSort(column)}
        aria-label={`Sort by ${label}`}
      >
        {label}
        {active &&
          (sortOrder === "asc" ? (
            <ArrowUp className="w-3 h-3" aria-hidden="true" />
          ) : (
            <ArrowDown className="w-3 h-3" aria-hidden="true" />
          ))}
      </button>
    </th>
  );
}

export function DocumentTable({
  documents,
  selectedIds,
  canOrganizeDocuments,
  canMutateDocuments,
  filenameColWidth,
  onResizeMouseDown,
  onResizeKeyDown,
  onResizeTouchStart,
  onSelectAll,
  onSelectOne,
  wikiStatusMap,
  // Optional so existing renderers (and their test doubles) that do not
  // track fetch failures keep compiling; absence simply means no document is
  // rendered as "status unavailable".
  wikiFetchFailedIds = EMPTY_WIKI_FETCH_FAILED_IDS,
  compilingDocIds,
  onCompileDocument,
  onDownload,
  onDelete,
  sortBy,
  sortOrder,
  onSort,
}: DocumentTableProps) {
  const tableScrollRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);

  // Issue #1256 (U-01), layout only: publish the distance from the viewport
  // bottom to this table's top edge (+8px) as `--documents-clearance`, so the
  // fixed Activity tray anchors above the table, as it does above the chat
  // composer (`--composer-clearance`, Composer.tsx). A fixed #1158 anchor
  // cannot: the table's top moves with the content above it (with a vault
  // selected the upload dropzone drops its 52px "Select a vault" notice).
  // The tray keeps its own floor (`md:bottom-54`), so a table below the fold
  // changes nothing. The top is measured in the page's unscrolled
  // coordinates (plus the scroll container's scrollTop), so scrolling never
  // moves the tray; any ancestor resizing (stats, upload queue, banners
  // appearing above) republishes it. Below md the card is display:none and
  // nothing is published. Removed on unmount. After mount, a short rAF loop
  // republishes until the top has held still for 10 frames (max 2s):
  // PageShell animates each route in with a transform that no resize event
  // reports.
  useEffect(() => {
    const card = cardRef.current;
    if (!card) return;
    const docStyle = document.documentElement.style;
    let scroller: HTMLElement | null = card.parentElement;
    while (scroller && !/(auto|scroll)/.test(getComputedStyle(scroller).overflowY)) {
      scroller = scroller.parentElement;
    }
    let lastTop = Number.NaN;
    const publish = () => {
      const rect = card.getBoundingClientRect();
      if (rect.height === 0) {
        lastTop = Number.NaN;
        docStyle.removeProperty("--documents-clearance");
        return;
      }
      lastTop = rect.top + (scroller?.scrollTop ?? 0);
      docStyle.setProperty(
        "--documents-clearance",
        `${Math.ceil(window.innerHeight - lastTop + 8)}px`,
      );
    };
    publish();
    let frame: number | null = null;
    if (typeof requestAnimationFrame !== "undefined") {
      const startedAt = performance.now();
      let stableFrames = 0;
      const settle = () => {
        const previousTop = lastTop;
        publish();
        stableFrames = Math.abs(lastTop - previousTop) < 0.5 ? stableFrames + 1 : 0;
        frame =
          stableFrames >= 10 || performance.now() - startedAt > 2000
            ? null
            : requestAnimationFrame(settle);
      };
      frame = requestAnimationFrame(settle);
    }
    const observer =
      typeof ResizeObserver !== "undefined" ? new ResizeObserver(publish) : null;
    for (let el: HTMLElement | null = card; el && el !== scroller; el = el.parentElement) {
      observer?.observe(el);
    }
    window.addEventListener("resize", publish);
    return () => {
      if (frame !== null) cancelAnimationFrame(frame);
      observer?.disconnect();
      window.removeEventListener("resize", publish);
      docStyle.removeProperty("--documents-clearance");
    };
  }, []);

  // Header checkbox state derives from the selection INTERSECTED with the
  // visible rows — never from size coincidence (selection.size ===
  // documents.length with disjoint ids must read unchecked). Checked = every
  // visible row selected; indeterminate = some but not all.
  const selectedVisibleCount = documents.reduce(
    (count, doc) => count + (selectedIds.has(String(doc.id)) ? 1 : 0),
    0
  );
  const allVisibleSelected =
    documents.length > 0 && selectedVisibleCount === documents.length;
  const headerChecked: boolean | "indeterminate" = allVisibleSelected
    ? true
    : selectedVisibleCount > 0
      ? "indeterminate"
      : false;

  const tableVirtualizer = useVirtualizer({
    count: documents.length,
    getScrollElement: () => tableScrollRef.current,
    estimateSize: () => 72,
    overscan: 5,
  });

  // Unmeasured-container fallback: until the virtualizer has measured its
  // scroll container (first ResizeObserver tick) — or inside any 0-height
  // container — the visible window is empty and the table would render ZERO
  // rows even though documents exist. Render the fetched window directly so
  // the table is never blank while unmeasured; the virtualizer takes over as
  // soon as a real rect arrives. (72 matches estimateSize above.)
  const ESTIMATED_ROW_HEIGHT = 72;
  const virtualItems = tableVirtualizer.getVirtualItems();
  const rowItems: VirtualItem[] =
    virtualItems.length > 0 || documents.length === 0
      ? virtualItems
      : documents.map(
          (_, index): VirtualItem => ({
            index,
            key: index,
            start: index * ESTIMATED_ROW_HEIGHT,
            size: ESTIMATED_ROW_HEIGHT,
            end: (index + 1) * ESTIMATED_ROW_HEIGHT,
            lane: 0,
          })
        );

  return (
    <Card ref={cardRef} className="hidden md:block">
      <CardContent className="p-0">
        <div ref={tableScrollRef} className="overflow-auto" style={{ maxHeight: "70vh" }}>
          <table
            className="w-full"
            style={{ tableLayout: "fixed" }}
            aria-rowcount={documents.length + 1}
            aria-colcount={10}
          >
            <caption className="sr-only">Documents List</caption>
            <thead style={{ position: "sticky", top: 0, zIndex: 10 }}>
              <tr role="row" className="border-b bg-muted" style={{ display: "flex" }}>
                <th scope="col" className="text-left p-4 font-medium flex-none w-12">
                  <Checkbox
                    checked={headerChecked}
                    onCheckedChange={onSelectAll}
                    disabled={!canOrganizeDocuments}
                    aria-label="Select all documents"
                  />
                </th>
                <th
                  scope="col"
                  className="text-left p-4 font-medium relative flex-none"
                  style={{ width: filenameColWidth, flexShrink: 0 }}
                >
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 hover:text-foreground"
                    onClick={() => onSort("file_name")}
                    aria-label="Sort by Filename"
                  >
                    Filename
                    {sortBy === "file_name" &&
                      (sortOrder === "asc" ? (
                        <ArrowUp className="w-3 h-3" aria-hidden="true" />
                      ) : (
                        <ArrowDown className="w-3 h-3" aria-hidden="true" />
                      ))}
                  </button>
                  {/* eslint-disable-next-line jsx-a11y-x/no-noninteractive-element-interactions -- APG window-splitter pattern; keyboard + touch parity provided (WCAG 2.1.1/2.5.1). */}
                  <div
                    className="absolute right-0 top-0 h-full w-1.5 cursor-col-resize hover:bg-border transition-colors touch-none"
                    onMouseDown={onResizeMouseDown}
                    onKeyDown={onResizeKeyDown}
                    onTouchStart={onResizeTouchStart}
                    role="separator"
                    aria-orientation="vertical"
                    aria-label="Resize filename column"
                    aria-valuemin={120}
                    aria-valuemax={600}
                    aria-valuenow={filenameColWidth}
                    tabIndex={0}
                  />
                </th>
                <SortHeader
                  label="Status"
                  column="status"
                  sortBy={sortBy}
                  sortOrder={sortOrder}
                  onSort={onSort}
                  className="w-[120px]"
                />
                <th scope="col" className="text-left p-4 font-medium flex-none w-[180px]">Progress</th>
                <th scope="col" className="text-left p-4 font-medium flex-none w-20">Chunks</th>
                <th scope="col" className="text-left p-4 font-medium flex-none w-[120px]">Wiki</th>
                <th scope="col" className="text-left p-4 font-medium flex-none w-[160px]">Tags</th>
                <SortHeader
                  label="Size"
                  column="file_size"
                  sortBy={sortBy}
                  sortOrder={sortOrder}
                  onSort={onSort}
                  className="w-[100px]"
                />
                <SortHeader
                  label="Uploaded"
                  column="created_at"
                  sortBy={sortBy}
                  sortOrder={sortOrder}
                  onSort={onSort}
                  className="w-[140px]"
                />
                <th scope="col" className="text-right p-4 font-medium flex-none w-[110px] sticky right-0 bg-muted">Actions</th>
              </tr>
            </thead>
            <tbody
              style={{ height: `${tableVirtualizer.getTotalSize()}px`, position: "relative" }}
            >
              {rowItems.map((virtualItem) => {
                const doc = documents[virtualItem.index];
                const docId = String(doc.id);
                const isSelected = Boolean(selectedIds.has(docId));
                return (
                  <tr
                    key={docId}
                    role="row"
                    aria-rowindex={virtualItem.index + 2}
                    data-index={virtualItem.index}
                    ref={tableVirtualizer.measureElement}
                    style={{
                      position: "absolute",
                      top: virtualItem.start,
                      left: 0,
                      width: "100%",
                      display: "flex",
                    }}
                    className={`border-b hover:bg-muted/50 ${isSelected ? "bg-muted/30" : ""}`}
                  >
                    <td className="p-4 flex-none w-12">
                      <Checkbox
                        checked={isSelected}
                        onCheckedChange={(checked) => onSelectOne(docId, !!checked)}
                        disabled={!canOrganizeDocuments}
                        aria-label={`Select ${doc.filename}`}
                      />
                    </td>
                    <td className="p-4 flex-none" style={{ width: filenameColWidth, flexShrink: 0 }}>
                      <div className="flex items-center gap-2">
                        <FileIcon filename={doc.filename} className="w-4 h-4 shrink-0" />
                        <Link
                          to={`/documents/${docId}`}
                          className="font-medium truncate max-w-full hover:underline"
                          title={doc.filename}
                        >
                          {doc.filename}
                        </Link>
                      </div>
                    </td>
                    <td
                      className="p-4 flex-none w-[120px]"
                      title={documentProgress(doc).errorMessage ?? undefined}
                    >
                      <StatusBadge
                        status={doc.metadata?.status as string}
                        chunksFailed={Number(doc.metadata?.chunks_failed ?? 0)}
                      />
                    </td>
                    <td className="p-4 flex-none w-[180px]">
                      <DocumentProgressCell doc={doc} />
                    </td>
                    <td className="p-4 flex-none w-20">
                      {(() => {
                        const count = Number(doc.metadata?.chunk_count ?? 0);
                        const status = doc.metadata?.status;
                        const isIndexed = status === "indexed";
                        const isFailed = status === "error" || status === "failed";
                        return (
                          <span
                            title={
                              isFailed
                                ? `${count} chunks · indexing failed`
                                : isIndexed
                                  ? `${count} chunks indexed`
                                  : count > 0
                                    ? `${count} chunks · indexing in progress`
                                    : "Awaiting chunking"
                            }
                            className={cn(
                              isFailed && "text-destructive",
                              !isIndexed && !isFailed && count > 0 && "text-muted-foreground italic"
                            )}
                          >
                            {count}
                          </span>
                        );
                      })()}
                    </td>
                    <td className="p-4 flex-none w-[120px]">
                      {(() => {
                        const ws = wikiStatusMap[docId];
                        const isCompiling =
                          compilingDocIds.has(docId) || ws?.wiki_status === "compiling";
                        // A FAILED wiki-status fetch is unknown, NOT
                        // uncompiled (#765 AC6), and a current failure takes
                        // precedence over ANY cached value (review rounds
                        // 2-3, PRR-037/B-2/R03 + critic round 3: the branch
                        // sits ABOVE the skipped/Compile interpretations so
                        // no stale cached value — not_compiled OR skipped —
                        // can mask the failure).
                        if (wikiFetchFailedIds.has(docId)) {
                          return (
                            <span
                              className="text-xs text-muted-foreground italic"
                              title="Wiki status unavailable — the status fetch failed."
                            >
                              Wiki status unavailable
                            </span>
                          );
                        }
                        // AC29 (#515): a document the compiler SKIPPED (no
                        // extractable knowledge) gets a distinct label — it is
                        // NOT uncompiled, so it must not offer the generic
                        // Compile affordance that invites a pointless retry.
                        if (ws?.wiki_status === "skipped") {
                          return (
                            <span
                              className="text-xs text-muted-foreground italic"
                              title="Wiki compile skipped — no extractable knowledge found in this document."
                            >
                              Skipped — no extractable knowledge
                            </span>
                          );
                        }
                        if (!ws || ws.wiki_status === "not_compiled") {
                          return (
                            <button
                              type="button"
                              className={`text-xs text-muted-foreground underline ${canOrganizeDocuments ? "hover:text-foreground cursor-pointer" : "cursor-not-allowed"}`}
                              onClick={() => onCompileDocument(docId)}
                              disabled={!canOrganizeDocuments || isCompiling}
                              title={canOrganizeDocuments ? "Compile wiki for this document" : "Write access to this vault is required to compile the wiki"}
                            >
                              {isCompiling ? "Queuing…" : "Compile"}
                            </button>
                          );
                        }
                        const color =
                          ws.wiki_status === "compiled"
                            ? "text-success"
                            : ws.wiki_status === "failed"
                              ? "text-destructive"
                              : "text-warning";
                        const label =
                          ws.wiki_status === "compiled"
                            ? `${ws.pages_count}p / ${ws.claims_count}c`
                            : ws.wiki_status === "compiling"
                              ? "Compiling…"
                              : "Failed";
                        return (
                          <button
                            type="button"
                            className={`text-xs font-mono bg-transparent border-0 p-0 ${color} ${canOrganizeDocuments ? "cursor-pointer" : "cursor-not-allowed"}`}
                            onClick={() => onCompileDocument(docId)}
                            disabled={!canOrganizeDocuments}
                            title={`Wiki: ${ws.wiki_status} — ${ws.pages_count} pages, ${ws.claims_count} claims, ${ws.lint_count} lint issues.${canOrganizeDocuments ? " Click to recompile." : " Write access to this vault is required to recompile."}`}
                            aria-label={`Recompile wiki for ${doc.filename}. Status: ${ws.wiki_status}.`}
                          >
                            {label}
                          </button>
                        );
                      })()}
                    </td>
                    <td className="p-4 flex-none w-[160px]">
                      <div className="flex flex-wrap gap-1">
                        {(doc.tags ?? []).slice(0, 3).map((tag) => (
                          <Badge key={tag.id} variant="outline" className="text-xs">
                            {tag.name}
                          </Badge>
                        ))}
                        {(doc.tags?.length ?? 0) > 3 && (
                          <Badge variant="secondary" className="text-xs">
                            +{(doc.tags?.length ?? 0) - 3}
                          </Badge>
                        )}
                      </div>
                    </td>
                    <td className="p-4 flex-none w-[100px]">{formatFileSize(doc.size)}</td>
                    <td className="p-4 flex-none w-[140px] text-muted-foreground">
                      {formatDate(doc.created_at)}
                    </td>
                    <td className="p-4 flex-none w-[110px] text-right sticky right-0 bg-card border-l border-border">
                      <Button
                        variant="ghost"
                        size="icon"
                        className="min-w-[44px] min-h-[44px]"
                        onClick={() => onDownload(doc)}
                        aria-label="Download document"
                      >
                        <Download className="w-4 h-4" aria-hidden="true" />
                      </Button>
                      {canMutateDocuments && (
                        <Button
                          variant="ghost"
                          size="icon"
                          className="min-w-[44px] min-h-[44px]"
                          onClick={() => onDelete(docId, doc.filename)}
                          aria-label="Delete document"
                        >
                          <Trash2 className="w-4 h-4 text-destructive" aria-hidden="true" />
                        </Button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </CardContent>
    </Card>
  );
}
