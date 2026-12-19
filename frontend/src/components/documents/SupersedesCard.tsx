import { useId, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { toast } from "sonner";
import { Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { NATIVE_SELECT_CLASS_NAME } from "@/lib/utils";
import { listDocuments, setDocumentSupersedes, type Document } from "@/lib/api";

// The list route caps per_page at 1000.
const CANDIDATE_PAGE_SIZE = 1000;

interface SupersedesCardProps {
  doc: Document;
  /** Vault ADMIN on the document's vault (issue #1343); the server enforces it too. */
  canAdmin: boolean;
  onUpdated: (updated: Document) => void;
}

/**
 * Supersession for one document (issue #1343): which same-vault document
 * this one supersedes. A vault admin can set or clear it. The candidate list
 * is fetched only when the editor opens.
 */
export function SupersedesCard({ doc, canAdmin, onUpdated }: SupersedesCardProps) {
  const selectId = useId();
  const editorId = useId();
  const toggleRef = useRef<HTMLButtonElement>(null);
  const [editing, setEditing] = useState(false);
  const [candidates, setCandidates] = useState<Document[] | null>(null);
  const [candidatesTotal, setCandidatesTotal] = useState(0);
  const [loadingCandidates, setLoadingCandidates] = useState(false);
  const [selected, setSelected] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const supersedesId = doc.supersedes_file_id ?? null;
  const nameOf = (fileId: number) =>
    candidates?.find((c) => Number(c.id) === fileId)?.filename ?? `Document #${fileId}`;
  const supersededBy = candidates?.filter((c) => c.supersedes_file_id === Number(doc.id)) ?? [];

  const toggleEditor = async () => {
    if (editing) {
      setEditing(false);
      return;
    }
    setEditing(true);
    setError(null);
    setSelected(supersedesId != null ? String(supersedesId) : "");
    if (candidates !== null || loadingCandidates || doc.vault_id == null) return;
    setLoadingCandidates(true);
    try {
      const res = await listDocuments({
        vaultId: doc.vault_id,
        perPage: CANDIDATE_PAGE_SIZE,
        sortBy: "file_name",
        sortOrder: "asc",
      });
      setCandidates(res.documents);
      setCandidatesTotal(res.total);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load documents");
    } finally {
      setLoadingCandidates(false);
    }
  };

  const save = async (value: number | null) => {
    setSaving(true);
    setError(null);
    try {
      const updated = await setDocumentSupersedes(doc.id, value);
      onUpdated(updated);
      setEditing(false);
      toggleRef.current?.focus();
      toast.success(value == null ? "Supersession cleared" : "Supersession updated");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update supersession");
    } finally {
      setSaving(false);
    }
  };

  const options = (candidates ?? []).filter((c) => String(c.id) !== String(doc.id));

  return (
    <Card>
      <CardHeader className="pb-2 pt-3 px-4 flex flex-row flex-wrap items-center justify-between gap-2">
        <CardTitle className="text-sm">Supersedes</CardTitle>
        {canAdmin && (
          <Button
            ref={toggleRef}
            size="sm"
            variant="outline"
            onClick={toggleEditor}
            aria-expanded={editing}
            aria-controls={editing ? editorId : undefined}
          >
            {editing ? "Cancel" : "Change"}
          </Button>
        )}
      </CardHeader>
      <CardContent className="px-4 pb-3 flex flex-col gap-2 text-sm min-w-0 break-words">
        <p data-testid="supersedes-state">
          {supersedesId != null ? (
            <>
              This document supersedes{" "}
              <Link className="underline" to={`/documents/${supersedesId}`}>
                {nameOf(supersedesId)}
              </Link>
              .
            </>
          ) : (
            <span className="text-muted-foreground">This document does not supersede another document.</span>
          )}
        </p>
        {supersededBy.length > 0 && (
          <p data-testid="superseded-by-state">
            Superseded by{" "}
            {supersededBy.map((c, i) => (
              <span key={c.id}>
                {i > 0 && ", "}
                <Link className="underline" to={`/documents/${c.id}`}>
                  {c.filename}
                </Link>
              </span>
            ))}
            .
          </p>
        )}
        {canAdmin && editing && (
          <div id={editorId} className="flex flex-col gap-2">
            {loadingCandidates ? (
              <p className="text-muted-foreground flex items-center gap-1">
                <Loader2 className="w-4 h-4 animate-spin" aria-hidden /> Loading documents…
              </p>
            ) : candidates !== null ? (
              <>
                <label htmlFor={selectId} className="text-muted-foreground">
                  Document this one supersedes
                </label>
                <select
                  id={selectId}
                  value={selected}
                  onChange={(e) => setSelected(e.target.value)}
                  disabled={saving}
                  className={NATIVE_SELECT_CLASS_NAME}
                >
                  <option value="">None</option>
                  {options.map((c) => (
                    <option key={c.id} value={String(c.id)}>
                      {c.filename}
                    </option>
                  ))}
                </select>
                {candidatesTotal > candidates.length && (
                  <p className="text-xs text-muted-foreground">
                    Showing the first {candidates.length} of {candidatesTotal} documents.
                  </p>
                )}
              </>
            ) : null}
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                onClick={() => save(selected === "" ? null : Number(selected))}
                disabled={saving || candidates === null}
                aria-label="Save supersession"
              >
                {saving && <Loader2 className="w-4 h-4 mr-1 animate-spin" aria-hidden />}
                Save
              </Button>
              {supersedesId != null && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => save(null)}
                  disabled={saving}
                  aria-label="Clear supersession"
                >
                  Clear
                </Button>
              )}
            </div>
          </div>
        )}
        {error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}
      </CardContent>
    </Card>
  );
}
