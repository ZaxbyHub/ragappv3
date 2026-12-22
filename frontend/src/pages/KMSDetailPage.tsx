import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { toast } from "sonner";
import { ArrowLeft, Download, Edit, Save, Trash2, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  deleteKMSEntry,
  downloadDocument,
  getKMSEntry,
  updateKMSEntry,
  type KMSEntry,
} from "@/lib/api";
import { MarkdownMessage } from "@/components/chat/MarkdownMessage";
import { PageTitleHeader } from "@/components/layout/PageTitleHeader";
import { ConfirmDialog } from "@/components/documents/ConfirmDialog";

const STATUS_VALUES = ["draft", "published", "archived"] as const;

export default function KMSDetailPage() {
  const { entryId } = useParams<{ entryId: string }>();
  const navigate = useNavigate();
  const id = Number(entryId);

  const [entry, setEntry] = useState<KMSEntry | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [summary, setSummary] = useState("");
  const [tags, setTags] = useState("");
  const [status, setStatus] = useState<string>("draft");
  const [saving, setSaving] = useState(false);
  // Issue #1160 AC3: the in-app confirmation dialog, not window.confirm.
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);

  // Generation token (issue #514 / UI-011): a late getKMSEntry response for a
  // previously-navigated entry id must never commit state for the entry
  // currently shown. Checked after the await and on the error/finally paths.
  const loadGenRef = useRef(0);

  const load = useCallback(async () => {
    if (!Number.isFinite(id)) {
      setError("Invalid entry id");
      setLoading(false);
      return;
    }
    const gen = ++loadGenRef.current;
    setLoading(true);
    setError(null);
    try {
      const e = await getKMSEntry(id);
      if (loadGenRef.current !== gen) return;
      setEntry(e);
      setTitle(e.title);
      setBody(e.body);
      setSummary(e.summary);
      setTags(e.tags.join(", "));
      setStatus(e.status);
    } catch (err) {
      if (loadGenRef.current !== gen) return;
      setError(err instanceof Error ? err.message : "Failed to load entry");
    } finally {
      if (loadGenRef.current === gen) {
        setLoading(false);
      }
    }
  }, [id]);

  useEffect(() => {
    load();
  }, [load]);

  async function handleSave() {
    if (!entry) return;
    setSaving(true);
    try {
      const updated = await updateKMSEntry(entry.id, {
        // A refresh may have changed the entry while the edit form was open.
        ...(title !== entry.title ? { title: title.trim() } : {}),
        ...(body !== entry.body ? { body } : {}),
        ...(summary !== entry.summary ? { summary } : {}),
        status,
        tags: tags.split(",").map((t) => t.trim()).filter(Boolean),
      });
      setEntry(updated);
      setTitle(updated.title);
      setBody(updated.body);
      setSummary(updated.summary);
      setEditing(false);
      toast.success("Entry saved");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save entry");
    } finally {
      setSaving(false);
    }
  }

  function handleDelete() {
    if (!entry) return;
    setConfirmDeleteOpen(true);
  }

  async function executeDelete() {
    if (!entry) return;
    try {
      await deleteKMSEntry(entry.id);
      toast.success("Entry deleted");
      navigate("/kms");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to delete entry");
    }
  }

  async function handleDownload() {
    if (!entry?.file_id) return;
    try {
      await downloadDocument(entry.file_id, entry.title);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Download failed");
    }
  }

  if (loading) {
    return (
      <div className="p-6 text-sm text-muted-foreground">Loading…</div>
    );
  }
  if (error || !entry) {
    return (
      <div className="p-6">
        <Button variant="ghost" size="sm" onClick={() => navigate("/kms")}>
          <ArrowLeft className="w-4 h-4 mr-1" /> Back
        </Button>
        <p className="text-sm text-destructive mt-4">{error ?? "Entry not found"}</p>
      </div>
    );
  }

  return (
    <ScrollArea className="h-full">
      <div className="flex flex-col gap-4 p-6 max-w-3xl mx-auto">
        {/* Header */}
        <PageTitleHeader
          before={
            <Button
              variant="ghost"
              size="icon"
              onClick={() => navigate("/kms")}
              aria-label="Back"
            >
              <ArrowLeft className="w-4 h-4" />
            </Button>
          }
          title={
            editing ? (
              <>
                <label htmlFor="kms-edit-title" className="sr-only">
                  Title
                </label>
                <Input
                  id="kms-edit-title"
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  className="text-lg font-semibold"
                />
              </>
            ) : (
              entry.title
            )
          }
          description={<span className="text-xs">{entry.slug}</span>}
          actions={
            <>
              {entry.source_type === "document" && entry.file_id != null && (
                <Button variant="outline" size="sm" onClick={handleDownload}>
                  <Download className="w-4 h-4 mr-1" />
                  Source
                </Button>
              )}
              {editing ? (
                <>
                  <Button variant="outline" size="sm" onClick={handleSave} disabled={saving}>
                    <Save className="w-4 h-4 mr-1" />
                    {saving ? "Saving…" : "Save"}
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label="Cancel edit"
                    onClick={() => {
                      setEditing(false);
                      setTitle(entry.title);
                      setBody(entry.body);
                      setSummary(entry.summary);
                      setTags(entry.tags.join(", "));
                      setStatus(entry.status);
                    }}
                  >
                    <X className="w-4 h-4" />
                  </Button>
                </>
              ) : (
                <>
                  <Button variant="outline" size="sm" onClick={() => setEditing(true)}>
                    <Edit className="w-4 h-4 mr-1" />
                    Edit
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={handleDelete}
                    aria-label="Delete entry"
                    className="text-destructive hover:text-destructive"
                  >
                    <Trash2 className="w-4 h-4" />
                  </Button>
                </>
              )}
            </>
          }
        />

        {/* Meta */}
        <div className="flex gap-2 flex-wrap items-center">
          {editing ? (
            <Select value={status} onValueChange={setStatus}>
              <SelectTrigger className="w-36">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {STATUS_VALUES.map((s) => (
                  <SelectItem key={s} value={s}>
                    {s}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          ) : (
            <Badge variant="outline">{entry.status}</Badge>
          )}
          <Badge variant="secondary" className="capitalize">
            {entry.source_type}
          </Badge>
        </div>

        {/* Tags */}
        {editing ? (
          <div>
            <Label htmlFor="kms-edit-tags">Tags (comma-separated)</Label>
            <Input
              id="kms-edit-tags"
              value={tags}
              onChange={(e) => setTags(e.target.value)}
            />
          </div>
        ) : (
          entry.tags.length > 0 && (
            <div className="flex flex-wrap gap-1">
              {entry.tags.map((tag) => (
                <Badge key={tag} variant="outline">
                  {tag}
                </Badge>
              ))}
            </div>
          )
        )}

        {/* Summary */}
        {editing ? (
          <div>
            <Label htmlFor="kms-edit-summary">Summary</Label>
            <Textarea
              id="kms-edit-summary"
              value={summary}
              onChange={(e) => setSummary(e.target.value)}
              rows={3}
            />
          </div>
        ) : (
          entry.summary && (
            <p className="text-sm text-muted-foreground">{entry.summary}</p>
          )
        )}

        {/* Body */}
        <Card>
          <CardHeader className="pb-2 pt-3 px-4">
            <CardTitle className="text-sm">Content</CardTitle>
          </CardHeader>
          <CardContent className="px-4 pb-3">
            {editing ? (
              <div>
                <Label htmlFor="kms-edit-body" className="sr-only">
                  Content (markdown)
                </Label>
                <Textarea
                  id="kms-edit-body"
                  value={body}
                  onChange={(e) => setBody(e.target.value)}
                  rows={16}
                  className="font-mono text-xs"
                />
              </div>
            ) : entry.body ? (
              // C42: the entry body is authored markdown — render it through
              // the app's shared safe markdown pipeline (react-markdown +
              // rehype-sanitize) instead of dumping the raw source in a <pre>.
              <div className="text-sm">
                <MarkdownMessage content={entry.body} />
              </div>
            ) : (
              <p className="text-xs text-muted-foreground italic">No content.</p>
            )}
          </CardContent>
        </Card>
      </div>
      <ConfirmDialog
        state={{
          open: confirmDeleteOpen,
          title: "Delete Entry",
          description: `Delete "${entry.title}"? This action cannot be undone.`,
          confirmLabel: "Delete",
          variant: "destructive",
          onConfirm: () => void executeDelete(),
        }}
        onOpenChange={setConfirmDeleteOpen}
      />
    </ScrollArea>
  );
}
