import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { FileText, Layers, HardDrive, CheckCircle } from "lucide-react";
import { cn } from "@/lib/utils";
import { formatFileSize } from "@/lib/formatters";
import type { DocumentStatsResponse } from "@/lib/api";

/**
 * Document-status filter a stat tile applies (issue #1166 AC3): `null` is
 * every document (the Total Documents tile); a string is the exact
 * `files.status` value the tile counts (the server's stats group by it and
 * the list route filters by it with the same equality).
 */
export type DocumentStatusFilter = string | null;

interface DocumentStatsCardsProps {
  stats: DocumentStatsResponse;
  /** The status filter currently applied to the table. */
  statusFilter?: DocumentStatusFilter;
  /** When provided, the document-count tiles become filter toggles. */
  onStatusFilterChange?: (filter: DocumentStatusFilter) => void;
}

/**
 * Stretched toggle over a tile (the card keeps its heading structure; the
 * button covers it so the whole tile is the click target and one tab stop).
 * The accessible name starts with the tile's visible label (WCAG 2.5.3).
 */
function TileToggle({
  label,
  pressed,
  onActivate,
}: {
  label: string;
  pressed: boolean;
  onActivate: () => void;
}) {
  return (
    <button
      type="button"
      aria-pressed={pressed}
      aria-label={label}
      onClick={onActivate}
      className="absolute inset-0 rounded-sm focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
    />
  );
}

export function DocumentStatsCards({
  stats,
  statusFilter = null,
  onStatusFilterChange,
}: DocumentStatsCardsProps) {
  const indexedCount = stats.documents_by_status?.indexed || 0;
  const interactive = onStatusFilterChange != null;
  const allPressed = interactive && statusFilter == null;
  const indexedPressed = interactive && statusFilter === "indexed";
  return (
    <div className="grid gap-4 md:grid-cols-4">
      <Card className={cn(interactive && "relative", allPressed && "ring-2 ring-primary")}>
        <CardContent className="pt-6">
          <div className="w-12 h-12 rounded-full bg-muted flex items-center justify-center mb-3" aria-hidden="true">
            <FileText className="h-6 w-6 text-muted-foreground" />
          </div>
          <CardHeader className="pt-0 pb-2">
            <CardDescription>Total Documents</CardDescription>
            <CardTitle className="text-3xl">{stats.total_documents}</CardTitle>
          </CardHeader>
        </CardContent>
        {interactive && (
          <TileToggle
            label={`Total Documents (${stats.total_documents}): show all documents`}
            pressed={allPressed}
            onActivate={() => onStatusFilterChange(null)}
          />
        )}
      </Card>
      <Card>
        <CardContent className="pt-6">
          <div className="w-12 h-12 rounded-full bg-muted flex items-center justify-center mb-3" aria-hidden="true">
            <Layers className="h-6 w-6 text-muted-foreground" />
          </div>
          <CardHeader className="pt-0 pb-2">
            <CardDescription>Total Chunks</CardDescription>
            <CardTitle className="text-3xl">{stats.total_chunks}</CardTitle>
          </CardHeader>
        </CardContent>
      </Card>
      <Card>
        <CardContent className="pt-6">
          <div className="w-12 h-12 rounded-full bg-muted flex items-center justify-center mb-3" aria-hidden="true">
            <HardDrive className="h-6 w-6 text-muted-foreground" />
          </div>
          <CardHeader className="pt-0 pb-2">
            <CardDescription>Total Size</CardDescription>
            <CardTitle className="text-3xl">{formatFileSize(stats.total_size_bytes)}</CardTitle>
          </CardHeader>
        </CardContent>
      </Card>
      <Card className={cn(interactive && "relative", indexedPressed && "ring-2 ring-primary")}>
        <CardContent className="pt-6">
          <div className="w-12 h-12 rounded-full bg-muted flex items-center justify-center mb-3" aria-hidden="true">
            <CheckCircle className="h-6 w-6 text-muted-foreground" />
          </div>
          <CardHeader className="pt-0 pb-2">
            <CardDescription>Indexed</CardDescription>
            <CardTitle className="text-3xl">{indexedCount}</CardTitle>
          </CardHeader>
        </CardContent>
        {interactive && (
          <TileToggle
            label={`Indexed (${indexedCount}): show only indexed documents`}
            pressed={indexedPressed}
            // Toggle: activating the pressed tile returns to all documents.
            onActivate={() => onStatusFilterChange(indexedPressed ? null : "indexed")}
          />
        )}
      </Card>
    </div>
  );
}
