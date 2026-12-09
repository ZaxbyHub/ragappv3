import type { ReactNode } from "react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { FileText, Layers, HardDrive, CheckCircle, Loader, XCircle } from "lucide-react";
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
  /**
   * True while a search, tag or folder filter also narrows the table (review
   * F5). The tiles count the whole vault, so no tile then claims (via
   * aria-pressed) that the table shows exactly what it counts.
   */
  narrowedByOtherFilters?: boolean;
}

/**
 * Status tiles (issue #1166 AC3 + maintainer extra X4). Each counts ONE exact
 * `files.status` value from the stats endpoint's GROUP BY and filters the
 * table with the list route's `status = ?` equality, so the tile's number is
 * exactly the filtered row count. `error` is the files table's failure
 * status (its CHECK constraint has no `failed`).
 */
const STATUS_TILES: ReadonlyArray<{
  status: string;
  label: string;
  action: string;
  icon: ReactNode;
}> = [
  {
    status: "indexed",
    label: "Indexed",
    action: "show only indexed documents",
    icon: <CheckCircle className="h-6 w-6 text-muted-foreground" />,
  },
  {
    status: "processing",
    label: "Processing",
    action: "show only documents being processed",
    icon: <Loader className="h-6 w-6 text-muted-foreground" />,
  },
  {
    status: "error",
    label: "Failed",
    action: "show only documents that failed to process",
    icon: <XCircle className="h-6 w-6 text-muted-foreground" />,
  },
];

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

function StatTile({
  icon,
  label,
  value,
  toggle,
}: {
  icon: ReactNode;
  label: string;
  value: ReactNode;
  toggle?: { name: string; pressed: boolean; onActivate: () => void };
}) {
  return (
    <Card className={cn(toggle && "relative", toggle?.pressed && "ring-2 ring-primary")}>
      {/* Icon beside the label, not stacked above it: six tiles must fit one
          row no taller than the four-tile row they replaced, or the table
          (and its row actions) drops under the Activity tray at 1366x768
          (k06 e2e, issue #769). */}
      <CardContent className="flex items-start justify-between gap-3 pt-6">
        <CardHeader className="min-w-0 p-0">
          <CardDescription>{label}</CardDescription>
          <CardTitle className="text-3xl">{value}</CardTitle>
        </CardHeader>
        <div className="w-10 h-10 shrink-0 rounded-full bg-muted flex items-center justify-center" aria-hidden="true">
          {icon}
        </div>
      </CardContent>
      {toggle && (
        <TileToggle label={toggle.name} pressed={toggle.pressed} onActivate={toggle.onActivate} />
      )}
    </Card>
  );
}

export function DocumentStatsCards({
  stats,
  statusFilter = null,
  onStatusFilterChange,
  narrowedByOtherFilters = false,
}: DocumentStatsCardsProps) {
  const interactive = onStatusFilterChange != null;
  // A tile is pressed only when the table shows exactly what it counts.
  const isPressed = (filter: DocumentStatusFilter) =>
    interactive && !narrowedByOtherFilters && statusFilter === filter;
  const allPressed = isPressed(null);
  return (
    <div className="grid gap-4 sm:grid-cols-2 md:grid-cols-3 xl:grid-cols-6">
      <StatTile
        icon={<FileText className="h-6 w-6 text-muted-foreground" />}
        label="Total Documents"
        value={stats.total_documents}
        toggle={
          interactive
            ? {
                name: `Total Documents (${stats.total_documents}): show all documents`,
                pressed: allPressed,
                onActivate: () => onStatusFilterChange(null),
              }
            : undefined
        }
      />
      <StatTile
        icon={<Layers className="h-6 w-6 text-muted-foreground" />}
        label="Total Chunks"
        value={stats.total_chunks}
      />
      <StatTile
        icon={<HardDrive className="h-6 w-6 text-muted-foreground" />}
        label="Total Size"
        value={formatFileSize(stats.total_size_bytes)}
      />
      {STATUS_TILES.map((tile) => {
        const count = stats.documents_by_status?.[tile.status] || 0;
        const pressed = isPressed(tile.status);
        return (
          <StatTile
            key={tile.status}
            icon={tile.icon}
            label={tile.label}
            value={count}
            toggle={
              interactive
                ? {
                    name: `${tile.label} (${count}): ${tile.action}`,
                    pressed,
                    // Toggle: activating the pressed tile returns to all documents.
                    onActivate: () => onStatusFilterChange(pressed ? null : tile.status),
                  }
                : undefined
            }
          />
        );
      })}
    </div>
  );
}
