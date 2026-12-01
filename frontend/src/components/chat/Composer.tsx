// Composer — extracted from TranscriptPane for maintainability.
// Handles draft persistence, auto-grow, slash commands, IME guard, file attachments.

import { useRef, useEffect, useLayoutEffect, useState, useCallback, useMemo, useSyncExternalStore } from "react";
import { flushSync } from "react-dom";
import { useInRouterContext, useLocation } from "react-router-dom";
import { useCommandPaletteAction, type CommandPaletteActionGuard } from "@/lib/commandPaletteActions";
import { useDropzone } from "react-dropzone";
import {
  Send,
  Square,
  Slash,
  Database,
  FileText,
  GitCompare,
  Calendar,
  ListChecks,
  Paperclip,
  X,
  AlertCircle,
} from "lucide-react";
import { motion, AnimatePresence } from "framer-motion";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Progress } from "@/components/ui/progress";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/stores/useChatStore";
import { useChatModeStore } from "@/stores/useChatModeStore";
import { useLlmHealthStore } from "@/stores/useLlmHealthStore";
import { useAuthStore } from "@/stores/useAuthStore";
import { useSettingsStore } from "@/stores/useSettingsStore";
import { useVaultStore } from "@/stores/useVaultStore";
import { useUploadStore } from "@/stores/useUploadStore";
import type { UploadFile } from "@/stores/useUploadStore";
import { useUploadMonitoring } from "@/hooks/useUploadMonitoring";
import { computeEffectiveChatMode } from "@/lib/chatMode";
import {
  MAX_INPUT_LENGTH,
  CHAT_INPUT_CAP_ADVISORY,
  chatInputAdvisoryBlocked,
  subscribeChatInputCap,
  getChatInputCapSnapshot,
} from "@/hooks/useSendMessage";
import { useEscapeToStop } from "@/hooks/useEscapeToStop";
import { toast } from "sonner";
import { currentDraftGeneration, getDraftKey } from "@/lib/chatDrafts";
import { normalizeAllowedExtension, serverAcceptsFilename } from "@/lib/uploadLimits";

// =============================================================================
// Types
// =============================================================================

interface SlashCommand {
  id: string;
  label: string;
  description: string;
  icon: React.ReactNode;
}

/**
 * State machine for an attachment chip from the moment the user drops it
 * onto the composer until it is fully indexed and searchable by RAG:
 *
 *   uploading → uploaded → indexing → indexed
 *                                  ↳ error (terminal, with message)
 *
 * The user can submit a query containing an attachment that is still in
 * the ``uploading``, ``uploaded``, or ``indexing`` states, but the UI shows
 * a warning that the file is not yet searchable. Failures surface the
 * backend error message and stay removable. Attachment state lives in the
 * shared upload store, so chips survive composer unmount/remount and their
 * indexing progress is driven by the shared batched status monitor.
 */
type AttachmentChipStatus =
  | "uploading"
  | "uploaded"
  | "indexing"
  | "indexed"
  | "error";

/**
 * `uploading` covers queued + in-flight byte transfers; `uploaded` means the
 * server accepted the bytes but no status snapshot has arrived yet; once the
 * monitor applies a non-terminal snapshot the chip shows `indexing`.
 */
function attachmentChipStatus(upload: UploadFile): AttachmentChipStatus {
  switch (upload.status) {
    case "pending":
    case "uploading":
      return "uploading";
    case "indexed":
      return "indexed";
    case "error":
    case "cancelled":
      return "error";
    default:
      // processing / indexing: bytes accepted.
      return upload.statusSeen ? "indexing" : "uploaded";
  }
}

interface ComposerProps {
  onSend: () => Promise<"sent" | "blocked">;
  onStop: () => void;
  isStreaming: boolean;
  className?: string;
  inputRef?: React.RefObject<HTMLTextAreaElement | null>;
}

// =============================================================================
// Constants
// =============================================================================

const SLASH_COMMANDS: SlashCommand[] = [
  { id: "summarize", label: "/summarize", description: "Summarize this document", icon: <FileText className="h-4 w-4" /> },
  { id: "compare",   label: "/compare",   description: "Compare these sources",   icon: <GitCompare className="h-4 w-4" /> },
  { id: "timeline",  label: "/timeline",  description: "Create a timeline",        icon: <Calendar className="h-4 w-4" /> },
  { id: "actions",   label: "/actions",   description: "List action items",        icon: <ListChecks className="h-4 w-4" /> },
];

// Draft key scheme + identity-boundary invalidation live in
// @/lib/chatDrafts (issue #823: the auth identity-switch reset shares them).

// Draft persistence bounds (issue #616): a leading+trailing debounce keeps
// rapid input bursts from rewriting the FULL draft string to localStorage
// on every change (write amplification that saturated the main thread with
// large drafts), and drafts beyond MAX_DRAFT_CHARS are never persisted —
// the stale key is dropped instead — so an oversized draft can never be
// restored into a session loop.
const DRAFT_DEBOUNCE_MS = 400;
const MAX_DRAFT_CHARS = MAX_INPUT_LENGTH;

// Plain-text pastes longer than this become a text/plain File attachment
// (issue #616) instead of flooding the composer textarea. Moderately long
// prompts (~4k chars ≈ 1k tokens) stay inline-editable; paste-sized input
// is clearly file material. Matches the threshold recorded in the frozen
// acceptance checks.
export const LARGE_PASTE_THRESHOLD = 4_000;

// =============================================================================
// Composer
// =============================================================================

// The receiver lives inside the router in the app; isolated Composer consumers
// retain their ordinary attachment controls without requiring a router provider.
function ComposerPaletteAction({ open, guardRef, isStreaming }: {
  open: () => void;
  guardRef: React.MutableRefObject<CommandPaletteActionGuard | null>;
  isStreaming: boolean;
}) {
  const { pathname } = useLocation();
  const chatRevision = useRef(0);
  useLayoutEffect(() => useChatStore.subscribe((next, previous) => {
    if (next.activeChatId !== previous.activeChatId) chatRevision.current += 1;
  }), []);
  const consumerGuard = useCommandPaletteAction({
    id: "attach-file",
    label: "Attach file",
    enabled: pathname === "/chat" && !isStreaming,
    execute: (dispatchGuard) => {
      if (dispatchGuard.isCurrent()) open();
    },
  });
  const revision = chatRevision.current;
  const chatId = useChatStore.getState().activeChatId;
  const attachmentGuard = useMemo(() => ({
    isCurrent: () => consumerGuard.isCurrent()
      && chatRevision.current === revision
      && useChatStore.getState().activeChatId === chatId,
  }), [chatId, consumerGuard, revision]);
  guardRef.current = attachmentGuard;
  useLayoutEffect(() => {
    guardRef.current = attachmentGuard;
    return () => {
      if (guardRef.current === attachmentGuard) guardRef.current = null;
    };
  }, [attachmentGuard, guardRef]);
  return null;
}

// Issue #1254: a failed health REQUEST says so instead of blaming a backend.
const HEALTH_CHECK_FAILED_TITLE = "Mode availability unknown (health check failed)";

export function Composer({ onSend, onStop, isStreaming, className, inputRef }: ComposerProps) {
  const inRouter = useInRouterContext();
  const attachmentGuardRef = useRef<CommandPaletteActionGuard | null>(null);
  const selectionGuards = useRef(new WeakMap<object, CommandPaletteActionGuard | null>());
  const pickerSequence = useRef(0);
  const [pickerOpening, setPickerOpening] = useState<{
    id: number; guard: CommandPaletteActionGuard | null;
  }>({ id: 0, guard: null });
  const internalRef = useRef<HTMLTextAreaElement>(null);
  const textareaRef = (inputRef ?? internalRef) as React.RefObject<HTMLTextAreaElement>;

  // Scoped selectors (issue #689 / TQ-sibling-batch-05-05): whole-store
  // destructures re-render the composer on every unrelated chat-store change;
  // individual selectors keep the #616 render budget.
  const input = useChatStore((s) => s.input);
  const setInput = useChatStore((s) => s.setInput);
  // Issue #823: composer drafts are keyed per principal so a failed removal
  // can never leak the previous user's unsent text to the next one.
  const draftPrincipalId = useAuthStore((s) => s.user?.id ?? null);
  const inputError = useChatStore((s) => s.inputError);
  const setInputError = useChatStore((s) => s.setInputError);
  // Issue #991: the effective cap is the server's chat_message_max_chars,
  // reactively subscribed (the loader fetches on first subscription and on
  // auth-owner replacement). While unresolved (pending/failed/legacy-
  // absent) the ADVISORY default drives display + change feedback only —
  // the awaited send gate blocks on unknown.
  const resolvedChatInputCap = useSyncExternalStore(subscribeChatInputCap, getChatInputCapSnapshot);
  const effectiveCap = resolvedChatInputCap ?? CHAT_INPUT_CAP_ADVISORY;
  // Re-validate the inline feedback when the bound changes at runtime (a
  // late settings arrival must re-flag an over-bound draft, never wipe it).
  // Foreign errors (session-create 403, vault gate) are NOT cleared on cap
  // transitions — only this feature's own bound messages are (review round 1).
  useEffect(() => {
    if (input.length > effectiveCap) {
      setInputError?.(`Input exceeds maximum length of ${effectiveCap} characters`);
    } else if (inputError !== null && /exceeds maximum length/i.test(inputError)) {
      setInputError?.(null);
    }
    // Bounded to cap transitions: input changes re-validate in handleChange.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [effectiveCap]);
  const activeChatId = useChatStore((s) => s.activeChatId);
  const storedChatMode = useChatModeStore((s) => s.chatMode);
  const setStoredChatMode = useChatModeStore((s) => s.setChatMode);
  const clearStoredChatMode = useChatModeStore((s) => s.clearChatMode);
  const temperature = useChatModeStore((s) => s.temperature);
  const setTemperature = useChatModeStore((s) => s.setTemperature);
  const retrievalMode = useChatModeStore((s) => s.retrievalMode);
  const setRetrievalMode = useChatModeStore((s) => s.setRetrievalMode);
  const citationMode = useChatModeStore((s) => s.citationMode);
  const setCitationMode = useChatModeStore((s) => s.setCitationMode);
  const metadataFilterDateFrom = useChatModeStore((s) => s.metadataFilterDateFrom);
  const setMetadataFilterDateFrom = useChatModeStore((s) => s.setMetadataFilterDateFrom);
  const metadataFilterDateTo = useChatModeStore((s) => s.metadataFilterDateTo);
  const setMetadataFilterDateTo = useChatModeStore((s) => s.setMetadataFilterDateTo);
  const metadataFilterTags = useChatModeStore((s) => s.metadataFilterTags);
  const setMetadataFilterTags = useChatModeStore((s) => s.setMetadataFilterTags);
  const metadataFilterAuthor = useChatModeStore((s) => s.metadataFilterAuthor);
  const setMetadataFilterAuthor = useChatModeStore((s) => s.setMetadataFilterAuthor);
  // Issue #1254: the default is the SERVER's saved value (filled by
  // PageShell's /settings fetch), never the unsaved Settings form.
  const defaultChatMode = useSettingsStore((s) => s.settings?.default_chat_mode);
  // Before the first probe completes the health is unknown, not down: no
  // health-based disable and no fallback (issue #1254). A failed probe keeps
  // the fail-closed disable but says the check failed.
  const healthUnknown = useLlmHealthStore((s) => s.lastCheckedAt === null);
  const healthCheckFailed = useLlmHealthStore((s) => s.checkFailed === true);
  const thinkingProbe = useLlmHealthStore((s) => s.thinking);
  const instantProbe = useLlmHealthStore((s) => s.instant);
  const thinkingHealthy = healthUnknown || thinkingProbe;
  const instantHealthy = healthUnknown || instantProbe;
  const refreshLlmHealth = useLlmHealthStore((s) => s.refresh);
  // Reflects the mode that will actually be sent, including health fallback,
  // so the toggle highlight cannot disagree with the request payload.
  const effectiveChatMode = computeEffectiveChatMode({
    stored: storedChatMode,
    defaultMode: defaultChatMode,
    thinkingHealthy,
    instantHealthy,
  });
  const desiredChatMode: "instant" | "thinking" =
    storedChatMode ?? defaultChatMode ?? "thinking";
  const isFallenBack = effectiveChatMode !== desiredChatMode;
  const serverDefaultMode: "instant" | "thinking" = defaultChatMode ?? "thinking";
  // Clicking the server default releases the pin; any other mode pins it.
  const selectChatMode = (mode: "instant" | "thinking") => {
    // Until the server default is known, a click always pins: releasing a
    // pin against an assumed default could follow the opposite mode once
    // settings load.
    if (defaultChatMode !== undefined && mode === serverDefaultMode) clearStoredChatMode();
    else setStoredChatMode(mode);
  };
  const pinnedSuffix = (mode: "instant" | "thinking") =>
    storedChatMode === mode && mode !== serverDefaultMode
      ? ` (pinned - click ${serverDefaultMode === "instant" ? "Instant" : "Thinking"} to follow the server default)`
      : "";

  // Poll backend LLM health on mount and every 30s so the Instant toggle
  // can disable when LM Studio is unreachable.
  useEffect(() => {
    refreshLlmHealth();
    const handle = setInterval(refreshLlmHealth, 30000);
    return () => clearInterval(handle);
  }, [refreshLlmHealth]);

  // Reactive active-vault selector (F-2): selecting the store's stable
  // getActiveVault function never re-renders when `vaults` arrives or
  // changes; deriving the vault here keeps the badge/empty-state in sync.
  // Optional chain is the repo's render-path convention for partial store
  // mocks (some suites' mock states predate the vaults field).
  const activeVault = useVaultStore((s) =>
    s.vaults?.find((v) => v.id === s.activeVaultId)
  );
  const activeVaultId = useVaultStore((s) => s.activeVaultId);

  // Slash command menu
  const [showSlashMenu, setShowSlashMenu] = useState(false);
  const [selectedCmd, setSelectedCmd] = useState(0);
  const [slashQuery, setSlashQuery] = useState("");
  const closeSlashMenu = useCallback(() => {
    setShowSlashMenu(false);
    setSlashQuery("");
    setSelectedCmd(0);
  }, []);

  // File attachments — shared upload store. Transfers run in the store's
  // bounded pool and indexing is monitored by the shared batched status
  // poller, so chips (and their progress) survive unmount/remount.
  const uploads = useUploadStore((s) => s.uploads);
  const chatAttachmentIds = useUploadStore((s) => s.chatAttachmentIds);
  const addUploads = useUploadStore((s) => s.addUploads);
  const attachToChat = useUploadStore((s) => s.attachToChat);
  const detachFromChat = useUploadStore((s) => s.detachFromChat);
  const removeUpload = useUploadStore((s) => s.removeUpload);
  useUploadMonitoring();

  const attachments: UploadFile[] = chatAttachmentIds
    .map((id) => uploads.find((u) => u.id === id))
    .filter((u): u is UploadFile => u !== undefined);
  const attachmentChips = attachments.map((upload) => ({
    upload,
    status: attachmentChipStatus(upload),
  }));

  // Draft — restore on session change, write on input changes
  const lastLoadedRef = useRef<string | null>(null);
  useEffect(() => {
    if (typeof window === "undefined") return;
    // The dedup key IS the storage key: a principal switch on the same
    // session id must re-restore from the new principal's key (issue #823).
    const key = getDraftKey(activeChatId, draftPrincipalId);
    if (lastLoadedRef.current === key) return;
    lastLoadedRef.current = key;
    try {
      const restored = localStorage.getItem(key) ?? "";
      setInput(restored);
      // Issue #991 review PRR-012: the restore replaces input programmatically —
      // clear any stale error, then re-flag when the restored draft itself is
      // over the advisory bound (named-bound feedback on restore).
      const restoredBlocked = chatInputAdvisoryBlocked(restored);
      setInputError?.(restoredBlocked);
    } catch { /* private mode */ }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeChatId, draftPrincipalId]);

  // Debounced draft persistence (issue #616). Leading+trailing: the first
  // change after an idle window writes synchronously (preserving the
  // single-change contract), a burst only updates the pending value, and
  // the trailing edge writes the final value once the window closes. The
  // key is captured when the write is scheduled, so a session switch
  // mid-debounce can never bleed a draft across sessions.
  const draftTimerRef = useRef<number | null>(null);
  const pendingDraftRef = useRef<{
    key: string;
    value: string;
    gen: number;
  } | null>(null);
  const lastWrittenRef = useRef<{
    key: string;
    value: string;
    gen: number;
  } | null>(null);

  const writeDraftNow = useCallback((key: string, value: string) => {
    try {
      if (value && value.length <= MAX_DRAFT_CHARS) localStorage.setItem(key, value);
      else localStorage.removeItem(key);
    } catch { /* ignore */ }
  }, []);

  const flushPendingDraft = useCallback(() => {
    if (draftTimerRef.current !== null) {
      window.clearTimeout(draftTimerRef.current);
      draftTimerRef.current = null;
    }
    const pending = pendingDraftRef.current;
    pendingDraftRef.current = null;
    // Issue #823: an identity switch (logout / different-principal login)
    // both cleared every stored draft and bumped the generation this write
    // was scheduled under. Executing it would resurrect the previous user's
    // unsent text; drop it instead.
    if (pending && pending.gen !== currentDraftGeneration()) return;
    const last = lastWrittenRef.current;
    // The generation is part of the "already persisted" comparison: an
    // identity switch deletes the stored key AND bumps the generation, so a
    // byte-identical draft typed by the NEXT identity must be written again
    // rather than skipped as already-persisted (review PRR-007).
    if (
      pending &&
      (last?.key !== pending.key ||
        last?.value !== pending.value ||
        last?.gen !== pending.gen)
    ) {
      writeDraftNow(pending.key, pending.value);
      lastWrittenRef.current = pending;
    }
  }, [writeDraftNow]);

  const persistDraft = useCallback((value: string) => {
    if (typeof window === "undefined") return;
    const key = getDraftKey(activeChatId, draftPrincipalId);
    // Session switched mid-debounce: the pending timer belongs to the OLD
    // session's key. Flush the old session's final value first, then take a
    // fresh leading edge so the new session's first write is synchronous
    // (a tab close right after switching must not lose it).
    if (draftTimerRef.current !== null && pendingDraftRef.current?.key !== key) {
      flushPendingDraft();
    }
    pendingDraftRef.current = { key, value, gen: currentDraftGeneration() };
    if (draftTimerRef.current !== null) return;
    // Leading edge: write immediately, then hold the trailing window open
    // for the burst that often follows (paste, IME, fast typing).
    writeDraftNow(key, value);
    lastWrittenRef.current = { key, value, gen: currentDraftGeneration() };
    draftTimerRef.current = window.setTimeout(() => {
      draftTimerRef.current = null;
      flushPendingDraft();
    }, DRAFT_DEBOUNCE_MS);
  }, [activeChatId, draftPrincipalId, writeDraftNow, flushPendingDraft]);

  // Synchronous clear used by the send path (issue #991: invoked only AFTER
  // the send pipeline reports admission — a blocked send keeps the draft):
  // once called, the draft must be gone from localStorage immediately, not
  // 400ms later.
  const clearDraftNow = useCallback(() => {
    if (typeof window === "undefined") return;
    if (draftTimerRef.current !== null) {
      window.clearTimeout(draftTimerRef.current);
      draftTimerRef.current = null;
    }
    pendingDraftRef.current = null;
    try {
      localStorage.removeItem(getDraftKey(activeChatId, draftPrincipalId));
      lastWrittenRef.current = null;
    } catch { /* ignore */ }
  }, [activeChatId, draftPrincipalId]);

  // Unmount: never lose the tail of a burst that had not hit the trailing
  // edge yet.
  useEffect(() => () => { flushPendingDraft(); }, [flushPendingDraft]);

  // Esc-to-stop: while a response is streaming, Escape stops generation.
  useEscapeToStop(isStreaming, onStop);

  // Auto-grow. Beyond the paste threshold the content can only ever clamp
  // to the 200px max anyway, so skip the forced synchronous layout once
  // the clamp is reached — re-measuring a huge textarea on every keystroke
  // was one leg of the issue #616 main-thread amplification.
  const adjustHeight = useCallback(() => {
    const el = textareaRef.current;
    if (!el) return;
    if (el.value.length > LARGE_PASTE_THRESHOLD && el.style.height === "200px") return;
    el.style.height = "auto";
    el.style.height = `${Math.max(44, Math.min(el.scrollHeight, 200))}px`;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  useEffect(() => { adjustHeight(); }, [input, adjustHeight]);

  // Filtered slash commands
  const filteredCmds = SLASH_COMMANDS.filter((c) =>
    c.label.toLowerCase().includes(slashQuery.toLowerCase())
  );

  const insertCommand = useCallback((cmd: SlashCommand) => {
    // Replace the last line without splitting/joining the whole value —
    // O(last line), not O(input) (issue #616).
    const lastBreak = input.lastIndexOf("\n");
    const head = lastBreak === -1 ? "" : input.slice(0, lastBreak + 1);
    const next = head + cmd.label + " ";
    setInput(next);
    persistDraft(next);
    closeSlashMenu();
    textareaRef.current?.focus();
  }, [input, setInput, persistDraft, textareaRef, closeSlashMenu]);

  // Input change
  const handleChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    const value = e.target.value;
    setInput(value);
    persistDraft(value);
    // Issue #991: change feedback against the effective cap (the awaited
    // send gate is the authority; this is advisory display feedback — raw
    // number, locale-independent, matching the useSendMessage strings).
    // Clear only this feature's own bound message — foreign errors (vault
    // gate, session-create failure) are owned by their flows (F-06).
    if (value.length > effectiveCap) {
      setInputError?.(`Input exceeds maximum length of ${effectiveCap} characters`);
    } else if (inputError !== null && /exceeds maximum length/i.test(inputError)) {
      setInputError?.(null);
    }

    // Slash-menu detection reads only the last line (issue #616): a full
    // value.split("\n") allocated the entire input on every keystroke.
    const last = value.slice(value.lastIndexOf("\n") + 1);
    if (last.startsWith("/") && !last.includes(" ")) {
      setShowSlashMenu(true);
      setSlashQuery(last.slice(1));
      setSelectedCmd(0);
    } else {
      closeSlashMenu();
    }
  };

  // Keyboard handler with IME guard
  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (showSlashMenu) {
      if (e.key === "ArrowDown") { e.preventDefault(); setSelectedCmd((p) => Math.min(p + 1, filteredCmds.length - 1)); return; }
      if (e.key === "ArrowUp")   { e.preventDefault(); setSelectedCmd((p) => Math.max(p - 1, 0)); return; }
      if (e.key === "Enter")     { e.preventDefault(); if (filteredCmds[selectedCmd]) insertCommand(filteredCmds[selectedCmd]); return; }
      if (e.key === "Escape")    { e.preventDefault(); setShowSlashMenu(false); return; }
    }
    // IME guard: nativeEvent.isComposing is true while CJK composition is in progress
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      handleSubmit();
    }
  };

  const handleSubmit = () => {
    if (!input.trim() || isStreaming) return;
    // Over the inline cap: surface the reason instead of silently no-op'ing
    // (issue #616 — the silent block trapped oversized drafts). Raw number,
    // locale-independent, matching the useSendMessage error strings. Issue
    // #991: the gate reads the reactive effective cap (server bound, or the
    // advisory default while unresolved).
    if (input.length > effectiveCap) {
      setInputError?.(`Input exceeds maximum length of ${effectiveCap} characters`);
      return;
    }
    // Hard-block sending while uploads are still transferring — there is
    // no file id yet to reference. Indexing-in-progress is a soft warning
    // only (the file may still be partially searchable, and we don't want
    // to block the user indefinitely if indexing is slow).
    if (attachmentChips.some((c) => c.status === "uploading")) {
      toast.error("Please wait for file uploads to complete.");
      return;
    }
    const indexingChips = attachmentChips.filter(
      (c) => c.status === "indexing" || c.status === "uploaded"
    );
    if (indexingChips.length > 0) {
      const indexingIds = new Set(indexingChips.map((c) => c.upload.id));
      toast.warning("Some files are still indexing", {
        description: `${indexingChips.map((c) => c.upload.file.name).join(", ")} may not be searchable yet.`,
        action: {
          label: "Send without these files",
          onClick: () => {
            void runAdmittedSend([...indexingIds]);
          },
        },
      });
      return;
    }
    void runAdmittedSend();
  };

  /**
   * Issue #991: BOTH send closures (normal submit and "Send without these
   * files") route through this ONE awaited-admission helper. Draft clearing
   * and attachment detachment happen ONLY after the send pipeline reports
   * the content was admitted — a blocked send (unknown/over server cap)
   * leaves the draft, input, and attachment associations intact so the user
   * can shorten and resend. `detachIds` optionally names indexing chips the
   * user explicitly chose to exclude.
   */
  const runAdmittedSend = async (detachIds?: string[] | Set<string>) => {
    const result = await onSend();
    closeSlashMenu();
    if (result !== "sent") return;
    clearDraftNow();
    if (detachIds) {
      for (const id of detachIds) detachFromChat(id);
    } else {
      // Keep attachments in the tray after send only if they failed —
      // fully indexed files have been used and empty-state chips add noise.
      attachmentChips
        .filter((c) => c.status !== "error")
        .forEach((c) => detachFromChat(c.upload.id));
    }
  };

  // =============================================================================
  // File upload
  // =============================================================================

  // Paste/drop enqueue through the shared upload store's bounded transfer
  // pool; the returned ids register the files as chat attachments so the
  // chips live in the store (surviving navigation) instead of this mount.
  // Issue #1052 (AC1/AC3): the extension predicate runs BEFORE enqueue so a
  // disallowed type is rejected client-side with the Documents dropzone's
  // message shape, never reaching addUploads' wasted transfer + late 400.
  // undefined allowlist = settings not loaded → the server still validates
  // (same gate as UploadDropzone's allowedExtensionsLoaded).
  const rawAllowedExtensions = useSettingsStore((s) => s.settings?.allowed_extensions);
  const allowedExtensionsLoaded = rawAllowedExtensions !== undefined;
  const allowedExtensions = Array.isArray(rawAllowedExtensions)
    ? rawAllowedExtensions.map(normalizeAllowedExtension)
    : null;
  // Returns the number of files actually queued, so callers that must not
  // consume a user gesture on a rejected attach (the large-text paste path
  // below — review PRR-001) can tell acceptance from decline.
  const enqueueFiles = useCallback(
    (files: File[], guard = attachmentGuardRef.current): number => {
      if (files.length === 0 || (inRouter && !guard) || (guard && !guard.isCurrent())) return 0;
      const acceptable = allowedExtensionsLoaded
        ? files.filter((file) => serverAcceptsFilename(file.name, allowedExtensions ?? []))
        : files;
      if (allowedExtensionsLoaded) {
        files
          .filter((file) => !serverAcceptsFilename(file.name, allowedExtensions ?? []))
          .forEach((file) => toast.error(`${file.name} (file type not allowed)`));
      }
      if (acceptable.length === 0) return 0;
      const queuedIds = addUploads(acceptable, activeVaultId ?? undefined);
      for (const id of queuedIds) {
        if (guard && !guard.isCurrent()) return 0;
        attachToChat(id);
      }
      return acceptable.length;
    },
    [activeVaultId, addUploads, attachToChat, inRouter, allowedExtensions, allowedExtensionsLoaded]
  );

  const { getRootProps, getInputProps, isDragActive, open: openFilePicker, rootRef } = useDropzone({
    noClick: true,
    noKeyboard: true,
    onDrop: (files, _rejections, event) => {
      // react-dropzone reads files asynchronously. The event retains the guard
      // captured before that work, including the native input's own opening.
      const guard = event && selectionGuards.current.has(event)
        ? selectionGuards.current.get(event) ?? null
        : attachmentGuardRef.current;
      if (event) selectionGuards.current.delete(event);
      enqueueFiles(files, guard);
    },
  });

  // Issue #1256 (U-01), layout only: publish the distance from the viewport
  // bottom to this composer's top edge (+8px) as `--composer-clearance`, so
  // the fixed Activity tray anchors above the composer however tall it wraps.
  // Removed on unmount: routes without a composer fall back to the tray's
  // own floor anchors. The composer can also MOVE without resizing (ChatShell
  // pads the chat column's <main> while the below-lg evidence sheet is open),
  // so the observer also watches the nearest <main>: a padding change resizes
  // its content box. After mount, a short rAF loop re-publishes every frame
  // until the composer's top has held still for 10 frames (max 2s): PageShell
  // animates each route in with a transform (motion `y: 8`), which
  // getBoundingClientRect includes but no resize/observer event reports. The
  // loop needs no knowledge of the animation's duration or owner.
  useEffect(() => {
    const root = rootRef?.current;
    if (!root) return;
    const docStyle = document.documentElement.style;
    let lastTop = Number.NaN;
    const publish = () => {
      const rect = root.getBoundingClientRect();
      lastTop = rect.top;
      docStyle.setProperty(
        "--composer-clearance",
        `${Math.ceil(window.innerHeight - rect.top + 8)}px`,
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
    observer?.observe(root);
    const column = root.parentElement?.closest("main");
    if (column) observer?.observe(column);
    window.addEventListener("resize", publish);
    return () => {
      if (frame !== null) cancelAnimationFrame(frame);
      observer?.disconnect();
      window.removeEventListener("resize", publish);
      docStyle.removeProperty("--composer-clearance");
    };
  }, [rootRef]);

  const openAttachmentPicker = () => {
    const guard = attachmentGuardRef.current;
    if (isStreaming || (inRouter && !guard) || (guard && !guard.isCurrent())) return;
    const id = ++pickerSequence.current;
    const selectionGuard = {
      isCurrent: () => pickerSequence.current === id && (!guard || guard.isCurrent()),
    };
    // Replace the input before its synchronous click. An old native dialog
    // cannot deliver a selection through a later opening's input handler;
    // the sequence also retires extraction that has already begun.
    flushSync(() => setPickerOpening({ id, guard: selectionGuard }));
    if (selectionGuard.isCurrent()) openFilePicker();
  };

  // Handle paste with files, and large plain-text pastes as attachments
  // (issue #616): paste-sized text becomes a text/plain File through the
  // same upload pipeline as dropped/attached files instead of flooding
  // the textarea. Small pastes keep the native inline insertion.
  const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const files = Array.from(e.clipboardData.files);
    if (files.length > 0) {
      e.preventDefault();
      enqueueFiles(files);
      return;
    }
    const text = e.clipboardData.getData("text/plain");
    // Intercept only when the attachment pipeline can actually accept the
    // file: with no vault selected addUploads would reject it outright and
    // the pasted text would be lost — fall through to native inline
    // insertion instead (the send-time vault requirement still applies).
    if (text.length > LARGE_PASTE_THRESHOLD && activeVaultId != null) {
      const file = new File([text], `pasted-text-${Date.now()}.txt`, { type: "text/plain" });
      // Decide BEFORE consuming the gesture. preventDefault() suppresses the
      // browser's native inline insertion, so running it first meant a
      // deployment whose allowlist omits .txt lost the pasted text entirely
      // while still being told "Pasted text attached as a file" (review
      // PRR-001). enqueueFiles already emitted the per-file rejection toast,
      // so a decline here needs no second message — and the text survives as
      // an inline paste, exactly the fall-through the no-vault guard above
      // already relies on.
      const accepted = enqueueFiles([file]);
      if (accepted === 0) return;
      e.preventDefault();
      toast.info("Pasted text attached as a file");
    }
  };

  const removeAttachment = (id: string) => {
    removeUpload(id);
    detachFromChat(id);
  };

  const hasUploading = attachmentChips.some((c) => c.status === "uploading");
  const hasIndexing = attachmentChips.some(
    (c) => c.status === "indexing" || c.status === "uploaded"
  );

  // =============================================================================
  // Render
  // =============================================================================

  return (
    <TooltipProvider>
      {inRouter && <ComposerPaletteAction open={openAttachmentPicker} guardRef={attachmentGuardRef} isStreaming={isStreaming} />}
      <div className={cn("relative", className)} {...getRootProps({
        onDrop: (event) => { selectionGuards.current.set(event, attachmentGuardRef.current); },
        onPaste: (event) => { selectionGuards.current.set(event, attachmentGuardRef.current); },
      })}>
        {/* Drag overlay */}
        {isDragActive && (
          <div className="absolute inset-0 z-20 flex items-center justify-center rounded-xl border-2 border-dashed border-primary bg-primary/5">
            <p className="text-sm font-medium text-primary">Drop files to upload</p>
          </div>
        )}

        {/* Vault context pill */}
        {activeVault && (
          <div className="mb-2 flex items-center gap-2">
            <Badge variant="secondary" className="gap-1.5 text-xs font-normal" aria-label={`Active vault: ${activeVault.name}`}>
              <Database className="h-3 w-3" aria-hidden />
              {activeVault.name}
            </Badge>
          </div>
        )}

        <span id="composer-help" className="sr-only">
          Press Enter to send, Shift+Enter for a new line, slash for commands, or paste/drop files to upload.
        </span>

        {/* Attachment tray */}
        {attachmentChips.length > 0 && (
          <div className="mb-2 flex flex-wrap gap-2" data-testid="attachment-tray">
            {attachmentChips.map(({ upload: att, status }) => {
              const statusText = (() => {
                switch (status) {
                  case "uploading":
                    return `Uploading ${att.uploadProgress}%`;
                  case "uploaded":
                    return "Uploaded · waiting for indexer";
                  case "indexing":
                    return "Indexing for search…";
                  case "indexed":
                    return att.chunkCount
                      ? `Indexed · ${att.chunkCount} chunks`
                      : "Ready · indexed";
                  case "error":
                    return att.error ?? (att.status === "cancelled" ? "Cancelled" : "Failed");
                }
              })();
              return (
                <div
                  key={att.id}
                  data-testid={`attachment-${status}`}
                  className={cn(
                    "flex items-center gap-2 rounded-sm border px-2 py-1.5 text-xs",
                    status === "error" && "border-destructive/50 bg-destructive/5",
                    status === "indexed" && "border-success/50 bg-success/5",
                    status === "uploaded" && "border-warning/40 bg-warning/5",
                    status === "indexing" && "border-warning/40 bg-warning/5",
                    status === "uploading" && "border-border bg-muted/50"
                  )}
                  aria-label={`Attachment ${att.file.name}: ${statusText}`}
                >
                  {status === "error" ? (
                    <AlertCircle className="h-3.5 w-3.5 text-destructive shrink-0" />
                  ) : (
                    <FileText className="h-3.5 w-3.5 text-muted-foreground shrink-0" />
                  )}
                  <span className="max-w-[120px] truncate" title={att.file.name}>
                    {att.file.name}
                  </span>
                  {status === "uploading" && (
                    <Progress value={att.uploadProgress} className="h-1 w-16" />
                  )}
                  <span
                    className={cn(
                      "text-[10px]",
                      status === "error" && "text-destructive",
                      status === "indexed" && "text-success",
                      (status === "uploaded" || status === "indexing") &&
                        "text-warning",
                      status === "uploading" && "text-muted-foreground"
                    )}
                  >
                    {statusText}
                  </span>
                  <button
                    onClick={() => removeAttachment(att.id)}
                    className="ml-1 inline-flex h-6 w-6 items-center justify-center rounded-sm text-muted-foreground hover:text-foreground focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
                    aria-label={`Remove ${att.file.name}`}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </div>
              );
            })}
            {hasIndexing && (
              <div
                role="status"
                className="text-[11px] text-warning self-center"
                aria-live="polite"
              >
                Some attachments are still indexing — they may not be searchable yet.
              </div>
            )}
          </div>
        )}

        {/* Composer container */}
        <div
          className={cn(
            "relative rounded-xl border bg-card shadow-xs transition-all duration-150",
            "ring-offset-background focus-within:border-primary/50 focus-within:ring-2 focus-within:ring-ring focus-within:ring-offset-2 focus-within:shadow-md focus-within:shadow-primary/5",
            isStreaming ? "border-primary/30" : "border-input",
          )}
        >
          {/* Textarea — readOnly during streaming but still scrollable and accessible */}
          <Textarea
            ref={textareaRef as React.Ref<HTMLTextAreaElement>}
            value={input}
            onChange={handleChange}
            onKeyDown={handleKeyDown}
            onPaste={handlePaste}
            placeholder={isStreaming ? "Generating..." : "Message... (Enter to send · Shift+Enter for newline · / for commands)"}
            className={cn(
              // Bare muted-foreground placeholder: the /60 override measured
              // 2.45:1 on the card surface in light theme (#777/UI-R3-03).
              "min-h-[44px] max-h-[200px] resize-none border-0 bg-transparent px-4 py-3",
              "text-sm placeholder:text-muted-foreground",
              "focus-visible:ring-0 focus-visible:ring-offset-0",
            )}
            readOnly={isStreaming}
            aria-label="Message input"
            aria-describedby={inputError ? "input-error composer-help" : "composer-help"}
            role="combobox"
            aria-expanded={showSlashMenu}
            aria-haspopup="listbox"
            aria-controls={showSlashMenu ? "slash-menu" : undefined}
            rows={1}
          />

          {/* Slash command menu */}
          <AnimatePresence>
            {showSlashMenu && (
              <motion.div
                id="slash-menu"
                role="listbox"
                aria-label="Slash commands"
                initial={{ opacity: 0, y: -6 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -6 }}
                transition={{ duration: 0.12 }}
                className="absolute bottom-full left-0 z-50 mb-2 w-72 overflow-hidden rounded-sm border border-border bg-popover shadow-lg"
              >
                <div className="max-h-64 overflow-y-auto py-1">
                  {filteredCmds.length === 0 ? (
                    <div className="px-3 py-4 text-center text-sm text-muted-foreground">No matching commands</div>
                  ) : (
                    filteredCmds.map((cmd, i) => (
                      <button
                        key={cmd.id}
                        onClick={() => insertCommand(cmd)}
                        onMouseEnter={() => setSelectedCmd(i)}
                        role="option"
                        aria-selected={i === selectedCmd}
                        className={cn(
                          "flex w-full items-center gap-3 px-3 py-2.5 text-left text-sm transition-colors",
                          i === selectedCmd ? "bg-accent text-accent-foreground" : "text-popover-foreground hover:bg-accent/50"
                        )}
                      >
                        <span className={cn("flex h-8 w-8 items-center justify-center rounded-sm", i === selectedCmd ? "bg-primary text-primary-foreground" : "bg-muted text-muted-foreground")}>
                          {cmd.icon}
                        </span>
                        <div>
                          <div className="font-medium">{cmd.label}</div>
                          <div className={cn("text-xs", i === selectedCmd ? "text-accent-foreground/70" : "text-muted-foreground")}>{cmd.description}</div>
                        </div>
                      </button>
                    ))
                  )}
                </div>
              </motion.div>
            )}
          </AnimatePresence>

          {/* Validation error */}
          {inputError && (
            <div id="input-error" role="alert" className="px-4 pb-2 text-xs text-destructive">
              {inputError}
            </div>
          )}

          {/* Toolbar — wraps instead of clipping (issue #689 / UI-R1-02): at
              common laptop widths the ~900px of controls exceed the composer
              box, so the trailing Send/Stop must stay in flow, not overflow. */}
          <div className="flex flex-wrap items-center justify-between gap-x-1 border-t border-border px-2 py-2">
            <div className="flex items-center gap-1">
              {/* Slash command hint */}
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-8 w-8 text-muted-foreground active:scale-95"
                    onClick={() => {
                      const next = input + "/";
                      setInput(next);
                      persistDraft(next);
                      setShowSlashMenu(true);
                      setSlashQuery("");
                      setSelectedCmd(0);
                      textareaRef.current?.focus();
                    }}
                    aria-label="Open slash commands"
                    tabIndex={0}
                  >
                    <Slash className="h-4 w-4" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent><p>Slash commands</p></TooltipContent>
              </Tooltip>

              {/* Attachment button */}
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-8 w-8 text-muted-foreground active:scale-95"
                    onClick={openAttachmentPicker}
                    aria-label="Attach file"
                    tabIndex={0}
                    disabled={isStreaming}
                  >
                    <Paperclip className="h-4 w-4" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent><p>Attach file</p></TooltipContent>
              </Tooltip>
              {/* Hidden dropzone input */}
              <input key={pickerOpening.id} {...getInputProps({
                onChange: (event) => { selectionGuards.current.set(event, pickerOpening.guard); },
              })} />
            </div>

            {/* Mode toggle (Instant / Thinking) */}
            <div className="flex min-w-0 flex-1 flex-col items-end gap-1">
              <div className="flex flex-wrap items-center justify-end gap-1">
                <div
                  role="radiogroup"
                  aria-label="Chat mode"
                  className="flex h-8 items-center rounded-sm border border-input text-xs overflow-hidden"
                >
                  <button
                    type="button"
                    role="radio"
                    aria-checked={effectiveChatMode === "instant"}
                    disabled={!instantHealthy || isStreaming}
                    onClick={() => selectChatMode("instant")}
                    title={
                      healthCheckFailed
                        ? HEALTH_CHECK_FAILED_TITLE
                        : !instantHealthy
                          ? "Instant mode unavailable (LM Studio unreachable)"
                          : (isFallenBack && desiredChatMode === "thinking"
                              ? "Instant — auto-selected because Thinking is unavailable"
                              : "Instant — fast, lightweight model") + pinnedSuffix("instant")
                    }
                    className={cn(
                      "h-full px-3 transition-colors",
                      effectiveChatMode === "instant"
                        ? "bg-primary text-primary-foreground"
                        : "text-muted-foreground hover:text-foreground hover:bg-accent",
                      (!instantHealthy || isStreaming) && "opacity-50 cursor-not-allowed",
                    )}
                  >
                    Instant
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={effectiveChatMode === "thinking"}
                    disabled={!thinkingHealthy || isStreaming}
                    onClick={() => selectChatMode("thinking")}
                    title={
                      healthCheckFailed
                        ? HEALTH_CHECK_FAILED_TITLE
                        : !thinkingHealthy
                          ? "Thinking mode unavailable (backend unreachable)"
                          : (isFallenBack && desiredChatMode === "instant"
                              ? "Thinking — auto-selected because Instant is unavailable"
                              : "Thinking — full-quality model") + pinnedSuffix("thinking")
                    }
                    className={cn(
                      "h-full px-3 border-l border-input transition-colors",
                      effectiveChatMode === "thinking"
                        ? "bg-primary text-primary-foreground"
                        : "text-muted-foreground hover:text-foreground hover:bg-accent",
                      (!thinkingHealthy || isStreaming) && "opacity-50 cursor-not-allowed",
                    )}
                  >
                    Thinking
                  </button>
                </div>

                {/* Temperature */}
                <Select
                  value={String(temperature)}
                  onValueChange={(v) => setTemperature(parseFloat(v))}
                  disabled={isStreaming}
                >
                  <SelectTrigger
                    className="h-8 w-[70px] text-xs"
                    aria-label="Temperature"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {[0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 2.0].map((t) => (
                      <SelectItem key={t} value={String(t)}>
                        {t.toFixed(1)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>

                {/* Retrieval mode */}
                <Select
                  value={retrievalMode}
                  onValueChange={(v) => setRetrievalMode(v as "auto" | "semantic" | "keyword")}
                  disabled={isStreaming}
                >
                  <SelectTrigger
                    className="h-8 w-[90px] text-xs"
                    aria-label="Retrieval mode"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="auto">Auto</SelectItem>
                    <SelectItem value="semantic">Semantic</SelectItem>
                    <SelectItem value="keyword">Keyword</SelectItem>
                  </SelectContent>
                </Select>

                {/* Citation mode */}
                <Select
                  value={citationMode}
                  onValueChange={(v) => setCitationMode(v as "enabled" | "disabled" | "required")}
                  disabled={isStreaming}
                >
                  <SelectTrigger
                    className="h-8 w-[95px] text-xs"
                    aria-label="Citation mode"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="enabled">Cite: On</SelectItem>
                    <SelectItem value="disabled">Cite: Off</SelectItem>
                    <SelectItem value="required">Cite: Req</SelectItem>
                  </SelectContent>
                </Select>

                {/* Metadata filter (issue #510 AC-16) — retrieval date/tags/author constraints.
                    Compact inputs matching the selector row's h-8 text-xs visual language. */}
                <Input
                  type="date"
                  value={metadataFilterDateFrom}
                  onChange={(e) => setMetadataFilterDateFrom(e.target.value)}
                  disabled={isStreaming}
                  aria-label="Filter from date"
                  title="Filter sources from this date"
                  className="h-8 w-[118px] text-xs px-2"
                />
                <Input
                  type="date"
                  value={metadataFilterDateTo}
                  onChange={(e) => setMetadataFilterDateTo(e.target.value)}
                  disabled={isStreaming}
                  aria-label="Filter to date"
                  title="Filter sources up to this date"
                  className="h-8 w-[118px] text-xs px-2"
                />
                <Input
                  type="text"
                  value={metadataFilterTags}
                  onChange={(e) => setMetadataFilterTags(e.target.value)}
                  disabled={isStreaming}
                  aria-label="Filter tags"
                  placeholder="Tags"
                  title="Comma-separated source tags"
                  className="h-8 w-[90px] text-xs px-2"
                />
                <Input
                  type="text"
                  value={metadataFilterAuthor}
                  onChange={(e) => setMetadataFilterAuthor(e.target.value)}
                  disabled={isStreaming}
                  aria-label="Filter author"
                  placeholder="Author"
                  title="Filter by source author"
                  className="h-8 w-[90px] text-xs px-2"
                />
              </div>
              {isFallenBack && (
                <span
                  role="status"
                  aria-live="polite"
                  className="text-[10px] text-warning"
                >
                  Using {effectiveChatMode} — {desiredChatMode} unavailable
                </span>
              )}
            </div>

            {/* Send / Stop */}
            {isStreaming ? (
              // Issue #1254: icon-only, the same footprint as Send, so the
              // toolbar does not reflow when streaming starts or stops.
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="destructive"
                    size="sm"
                    onClick={onStop}
                    className="h-8 w-8 shrink-0 rounded-full p-0 active:scale-95"
                    aria-label="Stop generating"
                  >
                    <Square className="h-3 w-3 fill-current" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent><p>Stop (Esc)</p></TooltipContent>
              </Tooltip>
            ) : (
              <Button
                size="sm"
                onClick={handleSubmit}
                disabled={!input.trim() || input.length > effectiveCap || hasUploading}
                className="h-8 w-8 shrink-0 rounded-full p-0 shadow-xs active:scale-95"
                aria-label="Send message"
                aria-describedby={inputError ? "input-error composer-help" : "composer-help"}
              >
                <Send className="h-3.5 w-3.5" />
              </Button>
            )}
          </div>
        </div>

        {/* Character count */}
        {input.length > effectiveCap * 0.75 && (
          <div
            className={cn(
              "mt-1 text-right text-[11px]",
              input.length > effectiveCap ? "text-destructive" : "text-muted-foreground"
            )}
            aria-live="polite"
          >
            {input.length}/{effectiveCap}
          </div>
        )}
      </div>
    </TooltipProvider>
  );
}
