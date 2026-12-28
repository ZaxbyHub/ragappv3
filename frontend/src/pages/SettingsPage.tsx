/**
 * Settings page — task-based 6-tab redesign (PR B).
 *
 * Tabs: Overview · Models · Documents · Retrieval · Wiki & Curator · Maintenance.
 * The legacy "AI" + "Advanced" tabs were contradictory (AI claimed
 * read-only via env vars; Advanced edited the same fields) and have been
 * removed. Models is now the single source of truth, with a per-field
 * source badge sourced from the backend's ``effective_sources`` map.
 *
 * Numeric inputs use the NumberInput primitive (draft-string semantics)
 * so blanks no longer collapse to 0 mid-edit. The sticky SaveDiscardFooter
 * persists across tab switches and shows the count of unsaved changes
 * plus per-tab dot indicators.
 *
 * Discard restores the snapshot taken at load. Save persists via PUT
 * /settings; the backend rejects (422) curator-enabled bodies missing
 * url/model.
 */
import { useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { useInRouterContext, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Card, CardContent, CardHeader } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Button } from "@/components/ui/button";
import {
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@/components/ui/tabs";
import { AlertTriangle } from "lucide-react";
import {
  getSettings,
  updateSettings,
  testConnections,
} from "@/lib/api";
import type { ConnectionTestResult, UpdateSettingsRequest } from "@/lib/api";
import { useTestMode } from "@/fixtures/TestModeContext";
import { mockSettings } from "@/fixtures/settings";
import { captureAuthPrincipalRole, subscribeAuthPrincipal } from "@/lib/api/auth-lifecycle";
import {
  useSettingsStore,
  type SettingsFormData,
  type SettingsTab,
} from "@/stores/useSettingsStore";
import { handleSettingsInputChange } from "@/components/settings/handleInputChange";
import type { HealthStatus } from "@/types/health";
import { useHealthCheck } from "@/hooks/useHealthCheck";
import { DocumentProcessingSettings } from "@/components/settings/DocumentProcessingSettings";
import { RAGSettings } from "@/components/settings/RAGSettings";
import { RetrievalSettings } from "@/components/settings/RetrievalSettings";
import { ModelsTab } from "@/components/settings/ModelsTab";
import { OverviewTab } from "@/components/settings/OverviewTab";
import { WikiCuratorSettings } from "@/components/settings/WikiCuratorSettings";
import { MaintenanceSettings } from "@/components/settings/MaintenanceSettings";
import { DraftRoomSettings } from "@/components/settings/DraftRoomSettings";
import { GeneralChatSettings } from "@/components/settings/GeneralChatSettings";
import { payloadTogglesDraftRoom } from "@/components/settings/draftRoomCapabilitiesInvalidation";
import { draftRoomKeys } from "@/lib/api/draftRoom";
import { SaveDiscardFooter } from "@/components/settings/SaveDiscardFooter";
import { PageTitleHeader } from "@/components/layout/PageTitleHeader";
import { ReindexConfirmDialog } from "@/components/settings/ReindexConfirmDialog";
import {
  IDENTITY_REINDEX_FIELDS,
  REINDEX_REQUIRED_FIELDS,
  fieldEquals,
  FIELD_TAB,
} from "@/stores/useSettingsStore";
import { useVaultStore } from "@/stores/useVaultStore";
import { useNavigationGuardStore } from "@/stores/useNavigationGuardStore";

const UNSAVED_SETTINGS_WARNING = "You have unsaved settings changes. Leave this page?";
const DISCARD_SETTINGS_WARNING = "Discard your unsaved settings changes?";
const SETTINGS_TABS: readonly SettingsTab[] = [
  "overview",
  "models",
  "documents",
  "retrieval",
  "wiki",
  "maintenance",
];

function tabFromLocation(): SettingsTab {
  const tab = new URLSearchParams(window.location.search).get("tab");
  return SETTINGS_TABS.includes(tab as SettingsTab) ? (tab as SettingsTab) : "overview";
}

// Instant endpoint fields the Models tab hides in unified topology (the
// backend ignores them there). Edits left over from split must not be sent:
// they are no longer validated client-side and the backend would reject an
// invalid one with a 422 naming a field the user cannot see.
const UNIFIED_HIDDEN_FIELDS: ReadonlyArray<keyof SettingsFormData> = [
  "instant_chat_url",
  "instant_chat_model",
  "instant_api_key",
  "instant_reasoning_control",
];

export function pickDirtyPayload(
  formData: SettingsFormData,
  loaded: SettingsFormData,
): UpdateSettingsRequest {
  const out: Record<string, unknown> = {};
  const hidden = formData.llm_topology === "unified" ? UNIFIED_HIDDEN_FIELDS : [];
  (Object.keys(formData) as Array<keyof SettingsFormData>).forEach((k) => {
    if (!fieldEquals(formData[k], loaded[k]) && !hidden.includes(k)) {
      out[k as string] = formData[k];
    }
  });
  return out as UpdateSettingsRequest;
}

function SettingsPageContent({
  health,
  connectionResult,
  isTestingConnections,
  onTestConnections,
  activeTab,
  onActiveTabChange,
}: {
  health: HealthStatus;
  connectionResult: ConnectionTestResult | null;
  isTestingConnections: boolean;
  onTestConnections: () => Promise<void>;
  activeTab: SettingsTab;
  onActiveTabChange: (value: string) => void;
}) {
  const principalRole = useSyncExternalStore(
    subscribeAuthPrincipal,
    captureAuthPrincipalRole,
    captureAuthPrincipalRole,
  );
  const testMode = useTestMode();
  const {
    settings,
    formData,
    loadedFormData,
    loading,
    saving,
    error,
    errors,
    reindexRequired,
    reindexIdentityChanged,
    setSettings,
    initializeForm,
    initializeFormAfterLoad,
    initializeFormAfterSave,
    setSaving,
    setError,
    setLoadError,
    setReindexRequired,
    setReindexIdentityChanged,
    updateFormField,
    validateForm,
    discard,
    dirtyFields,
  } = useSettingsStore();

  const activeVaultId = useVaultStore((s) => s.activeVaultId);
  const queryClient = useQueryClient();
  const [reindexDialogOpen, setReindexDialogOpen] = useState(false);
  // Donsetch's write-only credential is transient page state: it never enters
  // the settings store, the response shape, or browser persistence.
  const [donsetchApiKeyDraft, setDonsetchApiKeyDraft] = useState<string | null>(null);
  // Retry counter for the initial-load error card: incrementing it re-runs
  // the load effect (state-driven retry). The effect body does not read
  // the value — the dependency alone re-triggers the fetch.
  const [loadAttempt, setLoadAttempt] = useState(0);
  // K-21 (PR #1048 feedback): the shell now fills the settings store for every
  // page, so a non-null `settings` no longer means "this page loaded". Track
  // THIS page's load outcome so a failed GET /settings keeps the error card
  // (with Retry) instead of silently rendering the form over stale-or-default
  // values; reset on a successful (re)load.
  const [pageLoadFailed, setPageLoadFailed] = useState(false);

  useEffect(() => {
    if (testMode) {
      setSettings(mockSettings);
      initializeForm(mockSettings);
      return;
    }
    let mounted = true;
    const requestState = useSettingsStore.getState();
    const loadedSnapshot = { ...requestState.loadedFormData };
    getSettings()
      .then((data) => {
        if (mounted) {
          setPageLoadFailed(false);
          // A stale response (a save or clear completed while this GET was in
          // flight) must not update ANY representation: the store rejects it
          // and returns false, so the settings object keeps the newer save
          // too (feedback F-003, Stage B R1).
          const applied = initializeFormAfterLoad(data, loadedSnapshot);
          if (applied) {
            setSettings(data);
            setDonsetchApiKeyDraft(null);
          }
        }
      })
      .catch((err) => {
        if (mounted) {
          // setLoadError records the failure AND clears `loading` — the
          // plain setError left the skeleton rendered forever (UI-029).
          setPageLoadFailed(true);
          setLoadError(
            err instanceof Error ? err.message : "Failed to load settings",
          );
        }
      });
    return () => {
      mounted = false;
    };
  }, [
    setSettings,
    initializeForm,
    initializeFormAfterLoad,
    setLoadError,
    setPageLoadFailed,
    testMode,
    loadAttempt,
  ]);

  const dirtySet = dirtyFields();
  // Hidden unified-topology Instant fields are excluded from the save
  // payload (pickDirtyPayload); they must not arm the leave guard, the
  // beforeunload prompt, or a dirty dot the user cannot act on
  // (feedback F-005).
  if (formData.llm_topology === "unified") {
    UNIFIED_HIDDEN_FIELDS.forEach((f) => dirtySet.delete(f));
  }
  const hasDonsetchApiKeyDraft = donsetchApiKeyDraft !== null;
  const dirtyCount = dirtySet.size + (hasDonsetchApiKeyDraft ? 1 : 0);
  // Derived from the filtered set so the Models dot agrees with the guard.
  const tabDots: Record<SettingsTab, number> = {
    overview: 0,
    models: 0,
    documents: 0,
    retrieval: 0,
    wiki: 0,
    maintenance: 0,
  };
  dirtySet.forEach((f) => {
    const tab = FIELD_TAB[f];
    if (tab) tabDots[tab] += 1;
  });
  if (hasDonsetchApiKeyDraft) tabDots.maintenance += 1;
  const errorsByTab = useMemo(() => {
    const byTab: Partial<Record<SettingsTab, boolean>> = {};
    (Object.keys(errors) as Array<keyof SettingsFormData>).forEach((field) => {
      if (errors[field]) byTab[FIELD_TAB[field]] = true;
    });
    return byTab;
  }, [errors]);
  const effectiveSources = settings?.effective_sources ?? {};

  const setConfirmLeave = useNavigationGuardStore((state) => state.setConfirmLeave);
  useEffect(() => {
    if (!dirtyCount) {
      setConfirmLeave(null);
      return;
    }
    const confirmLeave = () => window.confirm(UNSAVED_SETTINGS_WARNING);
    setConfirmLeave(confirmLeave);
    const beforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    const onDocumentClick = (event: MouseEvent) => {
      // Only real cross-document navigations prompt. Modifier clicks
      // (new tab/window), download links, and same-document #fragment links
      // (the PageShell skip link) never leave the page, so prompting for
      // them was an accessibility regression (feedback FB-002).
      if (event.defaultPrevented) return;
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
        return;
      }
      const target = (event.target as HTMLElement | null)?.closest("a[href]");
      if (!target) return;
      const anchor = target as HTMLAnchorElement;
      if (anchor.target && anchor.target !== "_self") return;
      if (anchor.hasAttribute("download")) return;
      if ((anchor.getAttribute("href") ?? "").startsWith("#")) return;
      if (!confirmLeave()) {
        event.preventDefault();
        event.stopPropagation();
      }
    };
    window.addEventListener("beforeunload", beforeUnload);
    document.addEventListener("click", onDocumentClick, true);
    return () => {
      window.removeEventListener("beforeunload", beforeUnload);
      document.removeEventListener("click", onDocumentClick, true);
      setConfirmLeave(null);
    };
  }, [dirtyCount, setConfirmLeave]);

  // Wrapper that the legacy components call with a loose signature.
  // Implementation lives in components/settings/handleInputChange.ts so
  // it can be imported and exercised by tests directly. The legacy
  // components surface `e.target.value` strings; the helper coerces
  // numeric fields and intentionally drops blank input (preserves last
  // good value rather than overwriting with NaN/0). Known legacy
  // limitation: trailing-garbage input ("12abc") commits the partial
  // parse silently — the legacy components don't surface invalid state.
  // The Wiki & Curator tab uses NumberInput which owns its own draft
  // state and surfaces invalid via data-invalid.
  const handleInputChange = (
    field: keyof SettingsFormData,
    value: string | boolean | number,
  ) => {
    handleSettingsInputChange(field, value, updateFormField);
  };

  // Fields that are both dirty AND in the re-index-required set. Listed in
  // the confirmation dialog so the user sees exactly what triggered it.
  const dirtyReindexFields = useMemo(
    () =>
      Array.from(dirtySet).filter((f) =>
        REINDEX_REQUIRED_FIELDS.has(f),
      ) as string[],
    [dirtySet],
  );

  const persistSave = async () => {
    setSaving(true);
    setError(null);
    try {
      // Snapshot the form exactly as submitted: fields whose live value
      // moves on from this snapshot while the request is in flight are
      // post-submit edits that must survive the post-save re-init.
      const submitSnapshot: SettingsFormData = { ...formData };
      const submittedDonsetchApiKey = donsetchApiKeyDraft;
      const payload = pickDirtyPayload(formData, loadedFormData);
      if (submittedDonsetchApiKey !== null && submitSnapshot.donsetch_url) {
        // Credentials are sent only on an explicit replacement, together
        // with the endpoint they belong to. They are never stored in Zustand.
        payload.donsetch_url = submitSnapshot.donsetch_url;
        payload.donsetch_api_key = submittedDonsetchApiKey;
      }
      const updated = await updateSettings(payload);
      setSettings(updated);
      // Re-initialize so the snapshot reflects the new persisted state
      // and dirtyFields drops to zero — while re-applying any edits the
      // user made while the save was in flight so they are not silently
      // dropped and stay dirty (UI-031).
      initializeFormAfterSave(updated, submitSnapshot);
      setDonsetchApiKeyDraft((current) =>
        current === submittedDonsetchApiKey ? null : current,
      );
      // The sidebar nav gate (useDraftRoomVisible) reads capabilities via a
      // 5-minute-staleTime query — invalidate it so a saved toggle takes
      // effect immediately instead of waiting out the cache.
      if (payloadTogglesDraftRoom(payload)) {
        queryClient.invalidateQueries({ queryKey: draftRoomKeys.capabilities() });
      }
      if (dirtyReindexFields.length > 0) {
        setReindexRequired(true);
        // Sticky until dismissed (final-critic round 2): a later
        // non-identity save in the same session must not clear the 503
        // copy while the backend gate is still down — only an all-vault
        // reindex lifts it.
        setReindexIdentityChanged(
          useSettingsStore.getState().reindexIdentityChanged ||
            IDENTITY_REINDEX_FIELDS.some((field) =>
              dirtyReindexFields.includes(field),
            ),
        );
        toast.warning(
          "Settings saved. Existing document embeddings are stale — reindex required.",
        );
      } else {
        toast.success("Settings saved");
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to save settings";
      setError(msg);
      toast.error(msg);
    } finally {
      setSaving(false);
      setReindexDialogOpen(false);
    }
  };

  const handleSave = async () => {
    if (!validateForm()) {
      const validationErrors = useSettingsStore.getState().errors;
      const firstTabWithErrors = SETTINGS_TABS.find((tab) =>
        Object.keys(validationErrors).some(
          (field) => FIELD_TAB[field as keyof SettingsFormData] === tab,
        ),
      );
      if (firstTabWithErrors) onActiveTabChange(firstTabWithErrors);
      toast.error("Please fix the highlighted errors before saving.");
      return;
    }
    // If any re-index-required field is dirty, gate the save behind an
    // explicit confirmation so the consequence is acknowledged.
    if (dirtyReindexFields.length > 0) {
      setReindexDialogOpen(true);
      return;
    }
    await persistSave();
  };

  // Issue #622 (PRR-002): keys are write-only, so the Models tab can't clear
  // them through the dirty-payload save path (an empty form field equals the
  // loaded "" and is never sent). The Clear control PUTs an explicit empty
  // string, which the backend defines as "clear this key".
  const handleClearKey = async (
    field: "chat_api_key" | "instant_api_key" | "editorial_api_key",
  ): Promise<void> => {
    setError(null);
    try {
      // Only the cleared field counts as submitted: every other field's
      // snapshot is its loaded baseline, so unrelated unsaved edits differ
      // from the snapshot and survive the post-clear re-init (feedback
      // F-001 — the whole-form snapshot silently reverted them).
      const submitSnapshot: SettingsFormData = {
        ...loadedFormData,
        [field]: formData[field],
      };
      const updated = await updateSettings({
        [field]: "",
      } as UpdateSettingsRequest);
      setSettings(updated);
      initializeFormAfterSave(updated, submitSnapshot);
      toast.success("API key cleared");
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to clear API key";
      setError(msg);
      toast.error(msg);
      throw err;
    }
  };

  const handleDiscard = () => {
    // The Discard action restores loaded values and stays on this page — its
    // confirmation must describe that action, not leaving (feedback F-006).
    if (!window.confirm(DISCARD_SETTINGS_WARNING)) return;
    discard();
    setDonsetchApiKeyDraft(null);
    toast.info("Discarded unsaved changes");
  };

  const validationFailed = useMemo(() => {
    return Object.keys(errors).length > 0;
  }, [errors]);

  if (loading) {
    return (
      <div className="space-y-4">
        <Card>
          <CardHeader>
            <Skeleton className="h-6 w-[180px]" />
            <Skeleton className="h-4 w-[250px]" />
          </CardHeader>
          <CardContent className="space-y-6">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </CardContent>
        </Card>
      </div>
    );
  }

  // K-21: page-owned failure gate — a shell-filled store must not mask this
  // page's failed load behind the defaults form.
  if ((error && !settings) || pageLoadFailed) {
    return (
      <Card>
        <CardContent className="py-8 space-y-4">
          <p className="text-destructive text-center">Error: {error}</p>
          <div className="flex justify-center">
            <Button
              variant="outline"
              size="sm"
              onClick={() => setLoadAttempt((n) => n + 1)}
            >
              Retry
            </Button>
          </div>
        </CardContent>
      </Card>
    );
  }

  const tabTrigger = (value: SettingsTab, label: string) => (
    <TabsTrigger
      value={value}
      className="text-xs"
      aria-label={errorsByTab[value] ? `Errors in ${label}` : undefined}
    >
      <span className="flex items-center gap-1">
        {label}
        {tabDots[value] > 0 && (
          <span
            className="h-1.5 w-1.5 rounded-full bg-primary"
            aria-label={`${tabDots[value]} unsaved changes in ${label}`}
          />
        )}
      </span>
    </TabsTrigger>
  );

  return (
    <>
      {reindexRequired && (
        <div className="flex items-start gap-3 rounded-sm border border-warning/50 bg-warning/10 p-4">
          <AlertTriangle
            className="h-5 w-5 text-warning shrink-0 mt-0.5"
            aria-hidden
          />
          <div className="flex-1 min-w-0">
            <p className="text-sm font-medium text-warning">
              Reindex required
            </p>
            <p className="text-xs text-warning/80 mt-0.5">
              {reindexIdentityChanged
                ? "Changes to the embedding identity paused search, chat, memories, and wiki with an embedding-mismatch 503 and paused new uploads. Rebuild embeddings (all-vault reindex) from the Maintenance tab — the run must complete to restore readiness, and restarting does not clear it."
                : "Changes to chunk size or vector settings invalidate existing document embeddings. Rebuild embeddings (all-vault reindex) from the Maintenance tab so new and existing documents share the same settings."}
            </p>
          </div>
          <button
            onClick={() => {
              setReindexRequired(false);
              setReindexIdentityChanged(false);
            }}
            className="text-warning hover:text-warning/80 text-xs underline shrink-0"
          >
            Dismiss
          </button>
        </div>
      )}

      <Tabs
        value={activeTab}
        onValueChange={onActiveTabChange}
        className="w-full"
      >
        <TabsList className="flex-wrap h-auto gap-1 mb-4">
          {tabTrigger("overview", "Overview")}
          {tabTrigger("models", "Models")}
          {tabTrigger("documents", "Documents")}
          {tabTrigger("retrieval", "Retrieval")}
          {tabTrigger("wiki", "Wiki & Curator")}
          {tabTrigger("maintenance", "Maintenance")}
        </TabsList>

        <TabsContent value="overview">
          <OverviewTab
            health={health}
            connectionResult={connectionResult}
            isTestingConnections={isTestingConnections}
            onTestConnections={() => {
              void onTestConnections();
            }}
            curatorEnabled={formData.wiki_llm_curator_enabled}
            wikiEnabled={formData.wiki_enabled}
          />
        </TabsContent>

        <TabsContent value="models">
          <ModelsTab
            formData={formData}
            errors={errors}
            vaultId={activeVaultId}
            onChange={(f, v) =>
              updateFormField(f, v as SettingsFormData[typeof f])
            }
            effectiveSources={
              effectiveSources as Record<string, "kv" | "env" | "default">
            }
            onClearKey={handleClearKey}
            isAdmin={principalRole === "admin" || principalRole === "superadmin"}
            savedEditorialEndpoint={{
              url: loadedFormData.editorial_chat_url || loadedFormData.ollama_chat_url,
              model: loadedFormData.editorial_chat_model || loadedFormData.chat_model,
            }}
          />
        </TabsContent>

        <TabsContent value="documents" className="space-y-4">
          <DocumentProcessingSettings
            formData={formData}
            errors={errors}
            onChange={handleInputChange}
          />
        </TabsContent>

        <TabsContent value="retrieval" className="space-y-4">
          <RAGSettings
            formData={formData}
            errors={errors}
            onChange={handleInputChange}
          />
          <RetrievalSettings
            formData={formData}
            errors={errors}
            onChange={handleInputChange}
          />
        </TabsContent>

        <TabsContent value="wiki" className="space-y-4">
          <WikiCuratorSettings
            formData={formData}
            errors={errors}
            vaultId={activeVaultId}
            onChange={(f, v) =>
              updateFormField(f, v as SettingsFormData[typeof f])
            }
          />
        </TabsContent>

        <TabsContent value="maintenance" className="space-y-4">
          <GeneralChatSettings
            formData={formData}
            onChange={updateFormField}
            embeddedMode={settings?.general_chat_embedded === true}
            donsetchApiKeyDraft={donsetchApiKeyDraft}
            onDonsetchApiKeyDraftChange={setDonsetchApiKeyDraft}
            hasSavedDonsetchApiKey={
              settings?.general_chat_embedded === true &&
              settings.donsetch_api_key_set === true &&
              formData.donsetch_url === settings.donsetch_url
            }
            canTestSavedConnection={
              settings?.general_chat_embedded === true &&
              settings.general_chat_enabled === true &&
              formData.general_chat_enabled &&
              Boolean(formData.donsetch_url.trim()) &&
              formData.donsetch_url === settings.donsetch_url &&
              donsetchApiKeyDraft === null
            }
            saving={saving}
          />
          <DraftRoomSettings
            formData={formData}
            onChange={(f, v) =>
              updateFormField(f, v as SettingsFormData[typeof f])
            }
          />
          <MaintenanceSettings vaultId={activeVaultId} />
        </TabsContent>
      </Tabs>

      <SaveDiscardFooter
        dirtyCount={dirtyCount}
        invalid={validationFailed}
        saving={saving}
        onSave={handleSave}
        onDiscard={handleDiscard}
      />

      <ReindexConfirmDialog
        open={reindexDialogOpen}
        onOpenChange={(open) => {
          if (!saving) setReindexDialogOpen(open);
        }}
        dirtyReindexFields={dirtyReindexFields}
        onConfirm={persistSave}
        saving={saving}
      />
    </>
  );
}

function SettingsPageWithStatus({
  health,
  activeTab: routedActiveTab,
  onActiveTabChange: routedTabChange,
}: {
  health: HealthStatus;
  activeTab?: SettingsTab;
  onActiveTabChange?: (value: string) => void;
}) {
  // Outside a router (isolated renders) the page owns the tab and mirrors it
  // into the browser URL itself; inside a router the routed wrapper owns it.
  const [localActiveTab, setLocalActiveTab] = useState<SettingsTab>(tabFromLocation);
  const activeTab = routedActiveTab ?? localActiveTab;
  const onActiveTabChange =
    routedTabChange ??
    ((value: string) => {
      const nextTab = value as SettingsTab;
      setLocalActiveTab(nextTab);
      const url = new URL(window.location.href);
      url.searchParams.set("tab", nextTab);
      window.history.replaceState(window.history.state, "", url);
    });
  const [connectionResult, setConnectionResult] =
    useState<ConnectionTestResult | null>(null);
  const [isTestingConnections, setIsTestingConnections] = useState(false);

  const handleConnectionTest = async () => {
    setIsTestingConnections(true);
    try {
      const result = await testConnections();
      setConnectionResult(result);
      toast.success("Connection test completed");
    } catch (err) {
      const message = err instanceof Error ? err.message : "Connection test failed";
      toast.error(message);
      setConnectionResult(null);
    } finally {
      setIsTestingConnections(false);
    }
  };

  return (
    <div className="space-y-6 animate-in fade-in duration-300 pb-12">
      <PageTitleHeader
        title="Settings"
        description="Configure your application preferences"
      />
      <SettingsPageContent
        health={health}
        connectionResult={connectionResult}
        isTestingConnections={isTestingConnections}
        onTestConnections={handleConnectionTest}
        activeTab={activeTab}
        onActiveTabChange={onActiveTabChange}
      />
    </div>
  );
}

export default function SettingsPage() {
  const health = useHealthCheck();
  const inRouter = useInRouterContext();
  return inRouter ? <RoutedSettingsPageWithStatus health={health} /> : <SettingsPageWithStatus health={health} />;
}

function isSettingsTab(value: string | null): value is SettingsTab {
  return SETTINGS_TABS.includes(value as SettingsTab);
}

function RoutedSettingsPageWithStatus({ health }: { health: HealthStatus }) {
  const [searchParams, setSearchParams] = useSearchParams();
  const [activeTab, setActiveTab] = useState<SettingsTab>(() => {
    const tab = searchParams.get("tab");
    return isSettingsTab(tab) ? tab : "overview";
  });

  useEffect(() => {
    const tab = searchParams.get("tab");
    if (searchParams.has("stuckRecord")) setActiveTab("maintenance");
    else if (isSettingsTab(tab)) setActiveTab(tab);
  }, [searchParams]);

  const handleTabChange = (value: string) => {
    const nextTab = value as SettingsTab;
    setActiveTab(nextTab);
    // Keep the active tab in the URL so a reload or shared link restores it
    // (#1167); leaving the tab also drops a stuck-record deep link.
    const nextParams = new URLSearchParams(searchParams);
    nextParams.set("tab", nextTab);
    nextParams.delete("stuckRecord");
    setSearchParams(nextParams, { replace: true });
  };

  return <SettingsPageWithStatus health={health} activeTab={activeTab} onActiveTabChange={handleTabChange} />;
}
