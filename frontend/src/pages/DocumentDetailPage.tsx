import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { toast } from "sonner";
import { ArrowLeft, Download, Loader2, MessageSquare, Save } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ScrollArea } from "@/components/ui/scroll-area";
import { FileIcon } from "@/lib/fileIcon";
import { StatusBadge } from "@/components/shared/StatusBadge";
import { PageTitleHeader } from "@/components/layout/PageTitleHeader";
import { ParseQualityPanel } from "@/components/documents/ParseQualityPanel";
import { SupersedesCard } from "@/components/documents/SupersedesCard";
import { documentField } from "@/components/documents/documentProgress";
import { formatFileSize, formatDate } from "@/lib/formatters";
import { useChatModeStore } from "@/stores/useChatModeStore";
import { useVaultStore } from "@/stores/useVaultStore";
import { useUploadMonitoring } from "@/hooks/useUploadMonitoring";
import {
  getDocument,
  getDocumentRawBlob,
  setDocumentTags,
  downloadDocument,
  listTags,
  type Document,
  type Tag,
} from "@/lib/api";

const TEXT_EXTENSIONS = ["txt", "md", "markdown", "csv", "json", "log", "yaml", "yml"];

function extensionOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot >= 0 ? name.slice(dot + 1).toLowerCase() : "";
}

export default function DocumentDetailPage() {
  const { documentId } = useParams<{ documentId: string }>();
  const navigate = useNavigate();
  const id = Number(documentId);

  const [doc, setDoc] = useState<Document | null>(null);

  // Vault permission for this document (issue #767 AC4): set_document_tags
  // requires vault WRITE server-side, so the Save affordance mirrors it.
  // FAIL CLOSED: unknown/absent vault or unresolved permission disables Save
  // (no "unknown means writable" fallback).
  const vaults = useVaultStore((s) => s.vaults);
  const docVaultPermission =
    doc?.vault_id != null
      ? (vaults.find((v) => v.id === doc.vault_id)?.current_user_permission ?? null)
      : null;
  const canWriteDocVault = docVaultPermission === "write" || docVaultPermission === "admin";
  // Issue #1343: PUT /documents/{id}/supersedes requires vault ADMIN; same
  // fail-closed rule as above (unresolved permission hides the control).
  const canAdminDocVault = docVaultPermission === "admin";
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Live mirror of the doc slot, written SYNCHRONOUSLY at every setDoc call
  // site (issue #764 AC6) — never inside an updater (React may defer or re-run
  // updaters in the render phase). handleSaveTags combines it with the load
  // generation (loadGenRef) to decide whether its late result and success
  // toast belong to the document still on screen: the id mirror alone cannot
  // see a navigation whose next document is still loading.
  const docRef = useRef<Document | null>(null);
  // Save-generation token (issue #764 AC6): bumped per save so a stale save's
  // finally cannot clear a NEWER save's saving flag (which would re-enable
  // Save mid-save on the current document).
  const savingTagGenRef = useRef(0);

  const [allTags, setAllTags] = useState<Tag[]>([]);
  const [selectedTagIds, setSelectedTagIds] = useState<Set<number>>(new Set());
  const [savingTags, setSavingTags] = useState(false);

  const [previewText, setPreviewText] = useState<string | null>(null);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);

  const setScopeDocumentIds = useChatModeStore((state) => state.setScopeDocumentIds);

  // Keep the upload monitor alive while the detail page is open: a user who
  // navigates here mid-upload must still see progress converge (the hook is
  // refcounted, so unmounting this page disarms it only when no other
  // consumer — Composer, DocumentsPage — is mounted).
  useUploadMonitoring();

  // Generation token (issue #514 / UI-011): bumped on every load so a late
  // response for a previously-navigated document id can never commit state
  // for the document currently shown. Checked after EVERY await.
  const loadGenRef = useRef(0);
  // Latest in-flight preview request — cancelled on unmount so no preview
  // request outlives the page.
  const previewInFlightRef = useRef<{ controller: AbortController; gen: number } | null>(null);
  useEffect(() => () => previewInFlightRef.current?.controller.abort(), []);

  // The preview follows the most recent CURRENT load's payload (stale loads
  // are dropped in `load`, never reaching here); its COMMITS are additionally
  // generation-guarded below, which is what keeps a late blob from
  // overwriting the current document's preview (UI-011).
  const [previewSource, setPreviewSource] = useState<{ doc: Document; gen: number } | null>(null);

  const load = useCallback(async () => {
    if (!Number.isFinite(id)) {
      setError("Invalid document id");
      setLoading(false);
      return;
    }
    const gen = ++loadGenRef.current;
    setLoading(true);
    setError(null);
    try {
      const d = await getDocument(id);
      // UI-011: a stale getDocument response (for a document the user
      // navigated away from) must not overwrite the current document, its
      // tags, or the vault tag list.
      if (loadGenRef.current === gen) {
        setDoc(d);
        docRef.current = d;
        setSelectedTagIds(new Set((d.tags ?? []).map((t) => t.id)));
        // Issue #764 AC7: drop the PREVIOUS document's tag vocabulary before
        // this document's listTags resolves — a rejected listTags must render
        // as "no tags" (empty), never the prior document's checkboxes.
        setAllTags([]);
        // UI-011: the preview follows only the CURRENT load's payload. A
        // stale load must not re-trigger the preview effect: the effect's
        // cleanup would tear down the preview the user is looking at even
        // though the stale blob itself can never commit.
        setPreviewSource({ doc: d, gen });
      }
      if (d.vault_id != null) {
        try {
          const tags = await listTags(d.vault_id);
          if (loadGenRef.current === gen) {
            setAllTags(tags);
          }
        } catch {
          // Tag editing is best-effort; the empty reset above already hid the
          // previous document's vocabulary, so failure leaves an honest empty
          // state rather than stale checkboxes (issue #764 AC7).
        }
      }
    } catch (err) {
      if (loadGenRef.current === gen) {
        setError(err instanceof Error ? err.message : "Failed to load document");
      }
    } finally {
      if (loadGenRef.current === gen) {
        setLoading(false);
      }
    }
  }, [id]);

  useEffect(() => {
    load();
  }, [load]);

  // #765 AC7: converge the page's own status without a remount. This is a
  // DEDICATED background refresh, not the foreground load() — load() toggles
  // the skeleton, resets tag selection and vocabulary, replaces the preview,
  // and bumps the foreground generation; none of that may run on a poll. The
  // refresh merges ONLY the live status/progress fields into the current
  // document, is invalidated by any foreground load (generation compare) or
  // id change, never overlaps itself, and disarms on any terminal status
  // (pending/processing are the only non-terminal states the backend emits).
  const statusRefreshInFlightRef = useRef(false);
  const statusRefreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Consecutive failed refreshes (review round 1 PRR-010): the loop must
  // terminate when the document is gone or the request keeps failing —
  // previously a 404ing/deleted document was polled every 2 s forever.
  const statusRefreshFailuresRef = useRef(0);
  useEffect(() => {
    const STATUS_REFRESH_INTERVAL_MS = 2_000;
    const STATUS_REFRESH_MAX_FAILURES = 5;
    // A fresh route id must not inherit the previous document's in-flight
    // flag (review round 1 PRR-001 — Copilot, shard A and the critic all
    // independently reproduced the wedge): reset it on every effect run.
    statusRefreshInFlightRef.current = false;
    statusRefreshFailuresRef.current = 0;
    let disposed = false;
    const tick = () => {
      if (disposed) return;
      const docId = Number(id);
      if (!Number.isFinite(docId)) return;
      const current = docRef.current;
      // Only a LOADED document for THIS route id disarms the loop at a
      // terminal status. While the foreground load has not committed yet
      // (no doc, or the previous document still in the mirror) the tick has
      // nothing to converge and MUST re-arm — returning here would kill the
      // loop permanently and reintroduce the stuck-on-Processing symptom
      // (#765 AC7; caught in implementation review).
      const loadedForRoute = current != null && String(current.id) === String(id);
      if (!loadedForRoute) {
        statusRefreshTimerRef.current = setTimeout(tick, STATUS_REFRESH_INTERVAL_MS);
        return;
      }
      const currentStatus = current.metadata?.status as string | undefined;
      if (currentStatus !== "pending" && currentStatus !== "processing") {
        return;
      }
      if (statusRefreshInFlightRef.current) {
        // A request is already in flight: leave ONE successor armed rather
        // than returning bare-handed (review round 1 PRR-001 — the bare
        // return let a cross-document navigation wedge the new document's
        // loop permanently).
        statusRefreshTimerRef.current = setTimeout(tick, STATUS_REFRESH_INTERVAL_MS);
        return;
      }
      if (statusRefreshFailuresRef.current >= STATUS_REFRESH_MAX_FAILURES) {
        // The document has been deleted or the endpoint keeps failing
        // (PRR-010): stop instead of polling forever.
        return;
      }
      statusRefreshInFlightRef.current = true;
      const gen = loadGenRef.current;
      void getDocument(docId)
        .then((d) => {
          statusRefreshInFlightRef.current = false;
          statusRefreshFailuresRef.current = 0;
          if (disposed || loadGenRef.current !== gen) return;
          const previous = docRef.current;
          if (previous == null || String(previous.id) !== String(d.id)) return;
          // Refresh the FULL live metadata plus the top-level progress
          // fields (review round 1 B-5/R05: dropping production progress
          // surfaces and leaving stale chunks_failed/extraction_diagnostics
          // kept partial-status and failure copy wrong until reload). The
          // merge never touches loading/error/tags/preview state.
          const merged: Document = {
            ...previous,
            metadata: {
              ...previous.metadata,
              ...d.metadata,
            },
            progress_percent: d.progress_percent ?? previous.progress_percent,
            processed_units: d.processed_units ?? previous.processed_units,
            total_units: d.total_units ?? previous.total_units,
            phase: d.phase ?? previous.phase,
          } as Document;
          docRef.current = merged;
          setDoc(merged);
        })
        .catch(() => {
          statusRefreshInFlightRef.current = false;
          statusRefreshFailuresRef.current += 1;
        })
        .finally(() => {
          if (disposed) return;
          statusRefreshTimerRef.current = setTimeout(tick, STATUS_REFRESH_INTERVAL_MS);
        });
    };
    statusRefreshTimerRef.current = setTimeout(tick, STATUS_REFRESH_INTERVAL_MS);
    return () => {
      disposed = true;
      if (statusRefreshTimerRef.current !== null) {
        clearTimeout(statusRefreshTimerRef.current);
        statusRefreshTimerRef.current = null;
      }
    };
  }, [id]);

  // Inline preview for text-like and PDF documents.
  useEffect(() => {
    if (!previewSource) return;
    const { doc: previewDoc, gen } = previewSource;
    const ext = extensionOf(previewDoc.filename);
    const isText = TEXT_EXTENSIONS.includes(ext);
    const isPdf = ext === "pdf";
    if (!isText && !isPdf) return;

    // Guard against loading huge text files into a JS string (F-004). PDFs are
    // streamed into an object URL by the browser, so only text needs the cap.
    const MAX_TEXT_PREVIEW_BYTES = 5 * 1024 * 1024;
    if (isText && typeof previewDoc.size === "number" && previewDoc.size > MAX_TEXT_PREVIEW_BYTES) {
      if (loadGenRef.current === gen) {
        setPreviewText(
          `File too large to preview (${formatFileSize(previewDoc.size)}). Download to view.`
        );
      }
      return;
    }

    let revoked: string | null = null;
    const controller = new AbortController();
    // Supersede the previous preview request — but only when THIS run is the
    // newer load. When a stale document's late resolution started this run,
    // the current document's in-flight preview must survive (UI-011); its own
    // commit is generation-guarded below anyway.
    const previous = previewInFlightRef.current;
    if (previous && gen > previous.gen) previous.controller.abort();
    previewInFlightRef.current = { controller, gen };
    (async () => {
      try {
        const blob = await getDocumentRawBlob(previewDoc.id, controller.signal);
        // UI-011: check after EVERY await — a blob belonging to a superseded
        // load generation must never commit preview state.
        if (loadGenRef.current !== gen) return;
        if (isText) {
          const text = await blob.text();
          if (loadGenRef.current !== gen) return;
          setPreviewText(text);
        } else {
          const url = URL.createObjectURL(blob);
          if (loadGenRef.current !== gen) {
            URL.revokeObjectURL(url);
            return;
          }
          revoked = url;
          setPreviewUrl(url);
        }
      } catch {
        // Preview is best-effort.
      }
    })();
    return () => {
      if (revoked) URL.revokeObjectURL(revoked);
      // Abort THIS run's in-flight request: navigating from a previewable
      // document to a non-previewable one re-runs this effect with an early
      // return, so the cleanup is the only teardown that fires — without the
      // abort the old blob request would keep running until unmount.
      const inFlight = previewInFlightRef.current;
      if (inFlight && inFlight.gen === gen) {
        inFlight.controller.abort();
        previewInFlightRef.current = null;
      }
      setPreviewText(null);
      setPreviewUrl(null);
    };
  }, [previewSource]);

  const tagsDirty = useMemo(() => {
    if (!doc) return false;
    const current = new Set((doc.tags ?? []).map((t) => t.id));
    if (current.size !== selectedTagIds.size) return true;
    for (const tid of selectedTagIds) if (!current.has(tid)) return true;
    return false;
  }, [doc, selectedTagIds]);

  const toggleTag = (tagId: number, on: boolean) => {
    setSelectedTagIds((prev) => {
      const next = new Set(prev);
      if (on) next.add(tagId);
      else next.delete(tagId);
      return next;
    });
  };

  const handleSaveTags = async () => {
    if (!doc || doc.vault_id == null) return;
    const savedDocId = String(doc.id);
    const savedLoadGen = loadGenRef.current;
    const saveGen = ++savingTagGenRef.current;
    setSavingTags(true);
    try {
      const updated = await setDocumentTags(Number(doc.id), doc.vault_id, Array.from(selectedTagIds));
      // Issue #764 AC6: commit/toast only if THIS document is still the one on
      // screen. Two still-current signals, both needed: the live docRef must
      // still hold the saved id (a closed-over `doc` compare would be a
      // tautology), AND the load generation must be unchanged — a navigation
      // bumps loadGenRef before the next document's getDocument resolves, and
      // in that window docRef still names the previous document, so the id
      // check alone would let a stale save toast over the loading screen.
      const liveDoc = docRef.current;
      const stillCurrent =
        loadGenRef.current === savedLoadGen &&
        liveDoc !== null &&
        String(liveDoc.id) === savedDocId;
      if (!stillCurrent) return;
      // docRef is written at this call site, never inside the updater below:
      // React may defer or re-run updaters in the render phase, so the mirror
      // must not depend on them (the updater keeps its own live-prev guard as
      // a backstop against any other writer racing the slot).
      const nextDoc = { ...liveDoc, tags: updated };
      docRef.current = nextDoc;
      setDoc((prev) => {
        if (prev === null || String(prev.id) !== savedDocId) return prev;
        return { ...prev, tags: updated };
      });
      // Truthful success toast: it announces the document still on screen.
      toast.success("Tags updated");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to update tags");
    } finally {
      // Clear only if no NEWER save started meanwhile (issue #764 AC6): a
      // stale save's finally must not re-enable Save mid-save on the current
      // document.
      if (savingTagGenRef.current === saveGen) {
        setSavingTags(false);
      }
    }
  };

  // Issue #1343: merge only the supersession field into the document still
  // on screen (a late response for another document is dropped).
  const handleSupersedesUpdated = (updated: Document) => {
    const live = docRef.current;
    if (live === null || String(live.id) !== String(updated.id)) return;
    const next = { ...live, supersedes_file_id: updated.supersedes_file_id ?? null };
    docRef.current = next;
    setDoc(next);
  };

  const handleDownload = async () => {
    if (!doc) return;
    try {
      await downloadDocument(doc.id, doc.filename || `document-${doc.id}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Download failed");
    }
  };

  if (loading) {
    return <div className="p-6 text-sm text-muted-foreground">Loading…</div>;
  }
  if (error || !doc) {
    return (
      <div className="p-6">
        <Button variant="ghost" size="sm" onClick={() => navigate("/documents")}>
          <ArrowLeft className="w-4 h-4 mr-1" /> Back
        </Button>
        <p className="text-sm text-destructive mt-4">{error ?? "Document not found"}</p>
      </div>
    );
  }

  const status = (doc.metadata?.status as string | undefined) ?? "";
  const chunkCount = Number(doc.metadata?.chunk_count ?? 0);
  // Issue #1166 X3: the detail response names the vault; the vault store is
  // the fallback for an older response without it.
  const vaultName =
    doc.vault_name ??
    (doc.vault_id != null ? vaults.find((v) => v.id === doc.vault_id)?.name : undefined) ??
    null;
  const uploader = doc.uploaded_by ?? null;
  const uploaderLabel = uploader
    ? uploader.full_name
      ? `${uploader.full_name} (${uploader.username})`
      : uploader.username
    : "Not recorded";
  // Chat-eligible once chunks are embedded: "indexed", or "partial" (LIVE-03
  // — completed with embedding failures; the embedded chunks still retrieve).
  // This gate is deliberately broader than the status payload's `searchable`
  // flag (indexed-only, unscoped semantics): a partial document's embedded
  // segments become retrievable the moment they are explicitly named in a
  // document scope (RAGEngine query() admits scoped partial ids).
  const isSearchable = status === "indexed" || status === "partial";
  const chunksFailed = Number(doc.metadata?.chunks_failed ?? 0);
  const failureMessage =
    documentField<string>(doc, "error_message") ??
    (chunksFailed > 0 ? `${chunksFailed} chunks failed to embed` : null);
  const partialDescription =
    status === "partial"
      ? failureMessage?.startsWith("CSV_COLUMN_MISMATCH:")
        ? `${failureMessage.slice("CSV_COLUMN_MISMATCH:".length).trim().replace(/\.$/, "")}. Use Ask about this document to search the sections indexed earlier.`
        : (failureMessage ?? "Completed with failures")
      : null;
  const retainedCsvWarning =
    status === "indexed" && failureMessage?.startsWith("CSV_COLUMN_MISMATCH:")
      ? `Previous index is still searchable. ${failureMessage}`
      : null;
  // Truthful failure/cancelled copy (review round 1 PRR-027/R14): there is
  // no one-click reindex affordance to point at, so the copy states the
  // outcome and the real remediation instead of a nonexistent "retry from
  // Documents" action; and the message renders VISIBLE text in the Details
  // card, not only a title attribute on a disabled button
  // (disabled:pointer-events-none makes a title there unreachable).
  const failedCopy =
    status === "error" || status === "failed"
      ? "Indexing failed"
      : status === "cancelled"
        ? "Indexing was cancelled"
        : null;
  const failedDescription = failedCopy
    ? `${failedCopy}${failureMessage ? ` — ${failureMessage}` : ""}. Re-upload the document to index it again.`
    : null;

  const handleAskAboutDocument = () => {
    if (!doc || !isSearchable) return;
    // Scope the NEXT chat question to this document (issue #514 AC-23), then
    // route into the chat surface carrying the document id.
    setScopeDocumentIds([Number(doc.id)]);
    navigate({ pathname: "/chat", search: `?document_ids=${doc.id}` });
  };

  return (
    <ScrollArea className="h-full">
      {/* Issue #778 (WCAG 1.4.10): w-full min-w-0 pins this column to the
          shell content width — without it the column sized to its content
          (~346px) inside the 272px shell at 320px viewport and pushed the
          Tags card's Save button past the right edge. */}
      <div className="flex flex-col gap-4 p-6 max-w-3xl mx-auto w-full min-w-0">
        {/* Header */}
        <PageTitleHeader
          before={
            <div className="flex items-center gap-1">
              <Button variant="ghost" size="icon" onClick={() => navigate("/documents")} aria-label="Back">
                <ArrowLeft className="w-4 h-4" />
              </Button>
              <FileIcon filename={doc.filename} className="w-5 h-5 shrink-0" />
            </div>
          }
          // Issue #778 (WCAG 1.4.10): truncate is nowrap, so a long
          // filename's full width became the page column's min-content and
          // pushed the whole column past the viewport at 320px. line-clamp-1
          // keeps a single-line ellipsis look (it sets its own display, so no
          // `block` — a later .block rule would defeat the clamp);
          // break-all lets the min-content collapse.
          title={<span className="line-clamp-1 break-all" title={doc.filename}>{doc.filename}</span>}
          actions={
            <>
              <Button
                variant="outline"
                size="sm"
                onClick={handleAskAboutDocument}
                disabled={!isSearchable}
                title={
                  isSearchable
                    ? "Ask questions scoped to this document"
                    : failedCopy
                      ? failedDescription ?? failedCopy
                      : "Waiting until indexed — available once the document is searchable"
                }
              >
                <MessageSquare className="w-4 h-4 mr-1" />
                Ask about this document
              </Button>
              <Button variant="outline" size="sm" onClick={handleDownload}>
                <Download className="w-4 h-4 mr-1" />
                Download
              </Button>
            </>
          }
        />

        {/* Metadata */}
        <Card>
          <CardHeader className="pb-2 pt-3 px-4">
            <CardTitle className="text-sm">Details</CardTitle>
          </CardHeader>
          {/* Issue #778 (WCAG 1.4.10): break-words + min-w-0 lets the
              two-column details grid shrink below its longest unbreakable
              value at 320px. */}
          <CardContent className="px-4 pb-3 grid grid-cols-2 gap-3 text-sm min-w-0 break-words">
            <div>
              <p className="text-muted-foreground">Status</p>
              <StatusBadge status={status} chunksFailed={Number(doc.metadata?.chunks_failed ?? 0)} />
              {partialDescription && (
                <p className="text-xs text-warning mt-1">{partialDescription}</p>
              )}
              {retainedCsvWarning && (
                <p className="text-xs text-warning mt-1">{retainedCsvWarning}</p>
              )}
              {failedDescription && (
                <p className="text-xs text-destructive mt-1">{failedDescription}</p>
              )}
            </div>
            <div>
              <p className="text-muted-foreground">Chunks</p>
              <p>{chunkCount}</p>
            </div>
            {status === "processing" &&
              Number(doc.progress_percent ?? -1) >= 0 && (
                <div>
                  <p className="text-muted-foreground">Progress</p>
                  <p>{Number(doc.progress_percent).toFixed(0)}%</p>
                </div>
              )}
            <div>
              <p className="text-muted-foreground">Size</p>
              <p>{formatFileSize(doc.size)}</p>
            </div>
            <div>
              <p className="text-muted-foreground">Uploaded</p>
              <p>{formatDate(doc.created_at)}</p>
            </div>
            {/* Issue #1166 X3: where the document lives and who added it. */}
            <div>
              <p className="text-muted-foreground">Vault</p>
              <p>{vaultName ?? "Unknown vault"}</p>
            </div>
            <div>
              <p className="text-muted-foreground">Uploaded by</p>
              <p>{uploaderLabel}</p>
            </div>
          </CardContent>
        </Card>

        {/* Parse quality — extraction diagnostics (issue #514 / PRODUCT-ENH-06) */}
        <ParseQualityPanel doc={doc} />

        <SupersedesCard
          key={doc.id}
          doc={doc}
          canAdmin={canAdminDocVault}
          onUpdated={handleSupersedesUpdated}
        />

        {/* Tags */}
        <Card>
          <CardHeader className="pb-2 pt-3 px-4 flex flex-row flex-wrap items-center justify-between gap-2">
            <CardTitle className="text-sm">Tags</CardTitle>
            {doc.vault_id != null && (
              <Button
                size="sm"
                variant="outline"
                onClick={handleSaveTags}
                disabled={!canWriteDocVault || !tagsDirty || savingTags}
                title={
                  canWriteDocVault
                    ? "Save tag changes"
                    : docVaultPermission == null
                      ? "Vault access could not be determined; save is unavailable"
                      : "Write access to this vault is required to save tag changes"
                }
              >
                {savingTags ? (
                  <Loader2 className="w-4 h-4 mr-1 animate-spin" />
                ) : (
                  <Save className="w-4 h-4 mr-1" />
                )}
                Save
              </Button>
            )}
          </CardHeader>
          <CardContent className="px-4 pb-3">
            {allTags.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                No tags in this vault yet. Create tags from the Documents page.
              </p>
            ) : (
              <div className="flex flex-wrap gap-3">
                {allTags.map((tag) => (
                  <label key={tag.id} className="flex items-center gap-2 text-sm cursor-pointer">
                    <Checkbox
                      checked={selectedTagIds.has(tag.id)}
                      onCheckedChange={(c) => toggleTag(tag.id, !!c)}
                      aria-label={`Tag ${tag.name}`}
                    />
                    <Badge variant="outline">{tag.name}</Badge>
                  </label>
                ))}
              </div>
            )}
          </CardContent>
        </Card>

        {/* Preview */}
        {(previewText != null || previewUrl != null) && (
          <Card>
            <CardHeader className="pb-2 pt-3 px-4">
              <CardTitle className="text-sm">Preview</CardTitle>
            </CardHeader>
            <CardContent className="px-4 pb-3">
              {previewText != null ? (
                <pre className="text-xs whitespace-pre-wrap font-sans max-h-[60vh] overflow-auto">
                  {previewText}
                </pre>
              ) : previewUrl != null ? (
                /* Issue #778 (WCAG 1.4.10): the iframe's intrinsic min-width
                   (~300px as a replaced element) leaked into the page's
                   shrink-to-fit chain (Radix ScrollArea content wrapper) and
                   pushed the Tags card's Save button past the viewport edge
                   at 320px. An overflow-hidden wrapper zeroes the min-content
                   contribution (CSS: overflow != visible -> min-content 0). */
                <div className="min-w-0 overflow-hidden rounded border">
                  <iframe
                    src={previewUrl}
                    title={`Preview of ${doc.filename}`}
                    className="w-full h-[70vh] border-0"
                  />
                </div>
              ) : null}
            </CardContent>
          </Card>
        )}
      </div>
    </ScrollArea>
  );
}
