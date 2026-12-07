import { useEffect, useState } from "react";
import { toast } from "sonner";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { LoadingSpinner } from "@/components/LoadingSpinner";
import { EmptyState } from "@/components/EmptyState";
import { CheckCircle2, FileText, Trash2, RefreshCw } from "lucide-react";
import type { WikiPage } from "@/lib/api";
import { bulkWikiPageAction } from "@/lib/api";
import { formatDate } from "@/lib/formatters";
import { ConfirmDialog } from "@/components/documents/ConfirmDialog";

export const PAGE_TYPES = [
  { value: "", label: "All" },
  { value: "overview", label: "Overview" },
  { value: "entity", label: "Entities" },
  { value: "system", label: "Systems" },
  { value: "procedure", label: "Procedures" },
  { value: "acronym", label: "Acronyms" },
  { value: "qa", label: "Q&A" },
  { value: "contradiction", label: "Contradictions" },
  { value: "open_question", label: "Open Questions" },
] as const;

const STATUS_COLORS: Record<string, string> = {
  draft: "bg-muted text-muted-foreground",
  verified: "bg-success/10 text-success",
  stale: "bg-warning/10 text-warning",
  needs_review: "bg-primary/10 text-primary",
  archived: "bg-destructive/10 text-destructive",
};

interface WikiPageListProps {
  pages: WikiPage[];
  loading: boolean;
  onSelect: (pageId: number) => void;
  vaultId?: number | null;
  /** Called after a bulk action so the parent can refetch the current view. */
  onRefresh?: () => void;
  /** AC34 (#515): true while more pages remain (pages.length < total). */
  hasMore?: boolean;
  /** True while a Load-more request is in flight. */
  loadingMore?: boolean;
  /** Fetches the next page with the current filters and appends results. */
  onLoadMore?: () => void;
}

export function WikiPageList({ pages, loading, onSelect, vaultId, onRefresh, hasMore, loadingMore, onLoadMore }: WikiPageListProps) {
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [bulkLoading, setBulkLoading] = useState(false);
  // Issue #1160 AC3: the in-app confirmation dialog, not window.confirm.
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  // Review F4: the ids the user is confirming, captured when the dialog
  // opens. A background refetch clears `selectedIds` (effect below), so the
  // confirm must not read the live selection or it silently deletes nothing.
  const [pendingDeleteIds, setPendingDeleteIds] = useState<number[]>([]);

  // Clear selection when pages change
  useEffect(() => {
    setSelectedIds([]);
  }, [pages]);

  function toggleSelectAll() {
    if (selectedIds.length === pages.length) {
      setSelectedIds([]);
    } else {
      setSelectedIds(pages.map((p) => p.id));
    }
  }

  function handleBulkDelete() {
    if (!vaultId || selectedIds.length === 0) return;
    setPendingDeleteIds(selectedIds);
    setConfirmDeleteOpen(true);
  }

  async function executeBulkDelete() {
    const ids = pendingDeleteIds;
    if (!vaultId || ids.length === 0) return;
    // Pages no longer in the (refetched) list at confirm time.
    const unlisted = ids.filter((id) => !pages.some((page) => page.id === id)).length;
    setBulkLoading(true);
    try {
      const result = (await bulkWikiPageAction(vaultId, ids, "delete")) as
        | { deleted?: unknown }
        | undefined;
      // The server counts the pages it actually deleted; fall back to the
      // list's view when it does not say.
      const missing =
        typeof result?.deleted === "number" ? ids.length - result.deleted : unlisted;
      if (missing > 0) {
        toast.warning(
          `${missing} of ${ids.length} selected pages ${missing === 1 ? "was" : "were"} already gone and ${missing === 1 ? "was" : "were"} not deleted`
        );
      }
      setSelectedIds([]);
      setPendingDeleteIds([]);
      onRefresh?.();
    } catch (err) {
      // The api interceptor normalizes but does NOT render a toast — surface
      // the failure to the user so a failed bulk-delete is not silent (UI-INT-3).
      toast.error(err instanceof Error ? err.message : "Failed to delete pages");
    } finally {
      setBulkLoading(false);
    }
  }

  async function handleBulkStatusChange(status: string) {
    if (!vaultId || selectedIds.length === 0) return;
    setBulkLoading(true);
    try {
      await bulkWikiPageAction(vaultId, selectedIds, "update", { status });
      setSelectedIds([]);
      onRefresh?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to update page status");
    } finally {
      setBulkLoading(false);
    }
  }

  return (
    <div className="flex flex-col gap-2 h-full overflow-y-auto">
      {/* Bulk action bar */}
      {selectedIds.length > 0 && (
        <div className="flex items-center gap-2 px-2 py-2 bg-muted/50 rounded-md border border-border">
          <span className="text-xs font-medium">{selectedIds.length} selected</span>
          <Button
            variant="outline"
            size="sm"
            onClick={handleBulkDelete}
            disabled={bulkLoading}
            className="text-destructive hover:text-destructive text-xs h-7"
          >
            <Trash2 className="w-3 h-3 mr-1" />
            Delete
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => handleBulkStatusChange("draft")}
            disabled={bulkLoading}
            className="text-xs h-7"
          >
            <RefreshCw className="w-3 h-3 mr-1" />
            Set Draft
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => handleBulkStatusChange("verified")}
            disabled={bulkLoading}
            className="text-xs h-7"
          >
            <CheckCircle2 className="w-3 h-3 mr-1" />
            Mark Reviewed
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => handleBulkStatusChange("archived")}
            disabled={bulkLoading}
            className="text-xs h-7"
          >
            Archive
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setSelectedIds([])}
            className="text-xs h-7 ml-auto"
          >
            Clear
          </Button>
        </div>
      )}

      {loading && <LoadingSpinner label="Loading pages…" />}
      {!loading && pages.length === 0 && (
        <EmptyState
          icon={FileText}
          title="No pages found"
        />
      )}
      {!loading && pages.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 px-1 mb-1">
          <Checkbox
            checked={selectedIds.length === pages.length && pages.length > 0}
            onCheckedChange={toggleSelectAll}
            className="h-6 w-6"
            aria-label="Select all pages"
          />
          <span className="text-xs text-muted-foreground">Select all</span>
          {/* #1161: category totals over the loaded window (labeled as
              window counts — the list paginates). */}
          <span
            className="ml-auto flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground"
            aria-label="Category totals for the loaded pages"
          >
            {Object.entries(
              pages.reduce<Record<string, number>>((acc, p) => {
                acc[p.page_type] = (acc[p.page_type] ?? 0) + 1;
                return acc;
              }, {})
            ).map(([type, count]) => (
              <span key={type} className="rounded bg-secondary px-1.5 py-0.5">
                {type}: {count}
              </span>
            ))}
          </span>
        </div>
      )}
      {pages.map((page) => (
        // #866: the card is a layout surface, not a button — the open action
        // moved onto the title button below so the card never nests its
        // per-row Checkbox (an interactive control) inside an interactive
        // container (axe nested-interactive, serious).
        <Card
          key={page.id}
          className={`hover:bg-card/60 transition-colors ${selectedIds.includes(page.id) ? "ring-2 ring-primary/50" : ""}`}
        >
          <CardContent className="py-3 px-4">
            <div className="flex items-start gap-2">
              <Checkbox
                checked={selectedIds.includes(page.id)}
                onCheckedChange={(checked) => {
                  // Selection only — the title button owns opening the page.
                  if (!checked) {
                    setSelectedIds((prev) => prev.filter((id) => id !== page.id));
                  } else {
                    setSelectedIds((prev) => [...prev, page.id]);
                  }
                }}
                className="h-6 w-6 -mt-0.5 shrink-0"
                aria-label={`Select ${page.title}`}
              />
              <div className="flex items-start justify-between gap-2 flex-1 min-w-0">
                <div className="flex-1 min-w-0">
                  <button
                    type="button"
                    onClick={() => onSelect(page.id)}
                    className="block w-full text-left font-medium text-sm truncate hover:underline focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 rounded-sm"
                  >
                    {page.title}
                  </button>
                  <p className="text-xs text-muted-foreground truncate">{page.slug}</p>
                  {/* #1161: time label — the page's last update. */}
                  {page.updated_at && (
                    <p className="text-xs text-muted-foreground/80">
                      Updated {formatDate(page.updated_at)}
                    </p>
                  )}
                  {page.summary && (
                    <p className="text-xs text-muted-foreground mt-1 line-clamp-2">{page.summary}</p>
                  )}
                </div>
                <div className="flex flex-col items-end justify-between gap-2 shrink-0">
                  <Badge variant="outline" className="text-xs capitalize">{page.page_type}</Badge>
                  <span className={`text-xs px-1.5 py-0.5 rounded-full font-medium capitalize ${STATUS_COLORS[page.status] ?? ""}`}>
                    {page.status.replace("_", " ")}
                  </span>
                </div>
              </div>
            </div>
          </CardContent>
        </Card>
      ))}

      {/* AC34 (#515): Load-more pagination — shown while the loaded page count
          is below the filtered total; the follow-up request keeps the active
          search/type filters (the parent passes them through). */}
      {hasMore && onLoadMore && !loading && (
        <Button
          variant="outline"
          size="sm"
          className="self-center mt-2"
          onClick={onLoadMore}
          disabled={loadingMore}
        >
          {loadingMore ? "Loading…" : "Load more"}
        </Button>
      )}

      <ConfirmDialog
        state={{
          open: confirmDeleteOpen,
          title: "Delete Pages",
          description: `Delete ${pendingDeleteIds.length} selected page(s)? This action cannot be undone.`,
          confirmLabel: "Delete",
          variant: "destructive",
          onConfirm: () => void executeBulkDelete(),
        }}
        onOpenChange={setConfirmDeleteOpen}
      />
    </div>
  );
}
