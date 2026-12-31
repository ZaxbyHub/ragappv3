// Issue #1258: stepper acceptance checks (AC2-AC5). Uses the REAL
// DraftStageRail (not mocked) against the DraftWorkspace harness; leaf
// components and the draftRoom API are mocked exactly as in
// DraftWorkspace.test.tsx.
import { describe, expect, it, vi, beforeEach } from "vitest";
import {
  render as rtlRender,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { toast } from "sonner";

import { DraftWorkspace } from "./DraftWorkspace";
import { useDraftRoomUiStore } from "@/stores/useDraftRoomUiStore";
import {
  DRAFT_ROOM_DISABLED_MESSAGE,
  CANCEL_CONSEQUENCE,
  READY_BLOCKER_LABELS,
} from "./labels";
import { draftRoomKeys } from "@/lib/api/draftRoom";
import type {
  DraftDetail,
  DraftInput,
  DraftJob,
  DraftRoomCapabilities,
  DraftStage,
  DraftSummary,
} from "@/lib/api/draftRoom";

// jsdom has no ResizeObserver; several unmocked Radix primitives need it.
class MockResizeObserver {
  observe = vi.fn();
  unobserve = vi.fn();
  disconnect = vi.fn();
}
global.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;

const render: typeof rtlRender = (ui, options) =>
  rtlRender(ui, { wrapper: MemoryRouter, ...options });

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

// ---- Heavy leaf components are mocked to keep this file about DraftWorkspace's
// own wiring/logic, per the shell's test guidance. Each stub exposes the props
// that matter for assertions.
vi.mock("./DraftAssignmentForm", async () => {
  const actual = await vi.importActual<typeof import("./DraftAssignmentForm")>(
    "./DraftAssignmentForm",
  );
  return {
    ...actual,
    DraftAssignmentForm: (props: { inputs?: unknown[] }) => (
      <div data-testid="assignment-form">
        inputs:{props.inputs?.length ?? "none"}
      </div>
    ),
  };
});
vi.mock("./DraftSourceUpload", () => ({
  DraftSourceUpload: (props: {
    disabled?: boolean;
    disabledReason?: string;
    maxInputs: number;
    currentInputCount: number;
  }) => (
    <div data-testid="source-upload">
      disabled:{String(props.disabled)}|reason:{props.disabledReason ?? "none"}
      |max:{props.maxInputs}|count:
      {props.currentInputCount}
    </div>
  ),
}));
vi.mock("./DraftSourceList", () => ({
  DraftSourceList: (props: {
    locked: boolean;
    canEdit: boolean;
    lockedReason?: string;
    inputs: unknown[];
  }) => (
    <div data-testid="source-list">
      locked:{String(props.locked)}|canEdit:{String(props.canEdit)}|count:
      {props.inputs.length}
    </div>
  ),
}));
vi.mock("./DraftEditor", () => ({
  DraftEditor: (props: {
    value: string;
    onChange: (next: string) => void;
    disabled?: boolean;
    disabledReason?: string;
  }) => (
    <div>
      <label htmlFor="mock-editor">Draft content</label>
      <textarea
        id="mock-editor"
        value={props.value}
        disabled={props.disabled}
        onChange={(e) => props.onChange(e.target.value)}
      />
      {props.disabledReason && <p>{props.disabledReason}</p>}
    </div>
  ),
}));
vi.mock("./DraftPreview", () => ({
  DraftPreview: () => <div data-testid="preview" />,
}));
vi.mock("./DraftRevisionDiff", () => ({
  DraftRevisionDiff: () => <div data-testid="revision-diff" />,
}));
vi.mock("./DraftStageArtifact", () => ({
  DraftStageArtifact: (props: { stage: DraftStage | null }) => (
    <div data-testid="stage-artifact">{props.stage?.stage ?? "none"}</div>
  ),
}));
vi.mock("./DraftInspector", () => ({
  DraftInspector: (props: {
    stage: DraftStage | null;
    revisionId: number | null;
    jobId: number | null;
    canDispose: boolean;
    tier: string;
  }) => (
    <div data-testid="inspector">
      stage:{props.stage?.stage ?? "none"}|revision:{String(props.revisionId)}
      |job:{String(props.jobId)}| canDispose:{String(props.canDispose)}|tier:
      {props.tier}
    </div>
  ),
}));
vi.mock("./DraftReadyDialog", () => ({
  DraftReadyDialog: (props: {
    open: boolean;
    eligibility: { ok: boolean; blockers: string[] };
  }) =>
    props.open ? (
      <div data-testid="ready-dialog">
        ok:{String(props.eligibility.ok)}|blockers:
        {props.eligibility.blockers.join(",")}
      </div>
    ) : null,
}));
vi.mock("./DraftExportDialog", () => ({
  DraftExportDialog: (props: { open: boolean }) =>
    props.open ? <div data-testid="export-dialog" /> : null,
}));
vi.mock("./DraftPromoteDialog", () => ({
  DraftPromoteDialog: (props: { open: boolean; canWrite: boolean }) =>
    props.open ? (
      <div data-testid="promote-dialog">canWrite:{String(props.canWrite)}</div>
    ) : null,
}));

// The only real `ui/select` consumer left in DraftWorkspace itself (every
// other component that renders one is mocked above) is the retry-stage
// picker. Radix `Select` can't be driven with `userEvent.selectOptions` in
// jsdom (see frontend-testing-gotchas.md #2), so it is mocked to a plain
// button-per-item list that still exercises the real `onValueChange` wiring.
vi.mock("@/components/ui/select", async () => {
  const React = await import("react");
  const Ctx = React.createContext<(value: string) => void>(() => {});
  return {
    Select: ({
      onValueChange,
      children,
    }: {
      onValueChange: (v: string) => void;
      children: React.ReactNode;
    }) => React.createElement(Ctx.Provider, { value: onValueChange }, children),
    SelectTrigger: ({
      children,
      id,
      ...rest
    }: {
      children: React.ReactNode;
      id?: string;
      "aria-describedby"?: string;
    }) =>
      React.createElement(
        "div",
        { role: "group", "aria-label": "Retry from", id, ...rest },
        children,
      ),
    SelectValue: () => null,
    SelectContent: ({ children }: { children: React.ReactNode }) =>
      React.createElement("div", null, children),
    SelectItem: ({
      value,
      children,
    }: {
      value: string;
      children: React.ReactNode;
    }) => {
      const onValueChange = React.useContext(Ctx);
      return React.createElement(
        "button",
        { type: "button", onClick: () => onValueChange(value) },
        children,
      );
    },
  };
});

const {
  mockListDraftJobs,
  mockGetDraftStages,
  mockListDraftRevisions,
  mockGetDraftRevision,
  mockListDraftFindings,
  mockUpdateDraft,
  mockCompileDraft,
  mockCancelDraftJob,
  mockRetryDraftJob,
  mockCreateDraftRevision,
  mockDeleteDraft,
  mockRestoreDraft,
  mockArchiveDraft,
} = vi.hoisted(() => ({
  mockListDraftJobs: vi.fn(),
  mockGetDraftStages: vi.fn(),
  mockListDraftRevisions: vi.fn(),
  mockGetDraftRevision: vi.fn(),
  mockListDraftFindings: vi.fn(),
  mockUpdateDraft: vi.fn(),
  mockCompileDraft: vi.fn(),
  mockCancelDraftJob: vi.fn(),
  mockRetryDraftJob: vi.fn(),
  mockCreateDraftRevision: vi.fn(),
  mockDeleteDraft: vi.fn(),
  mockRestoreDraft: vi.fn(),
  mockArchiveDraft: vi.fn(),
}));

vi.mock("@/lib/api/draftRoom", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api/draftRoom")>(
    "@/lib/api/draftRoom",
  );
  return {
    ...actual,
    listDraftJobs: mockListDraftJobs,
    getDraftStages: mockGetDraftStages,
    listDraftRevisions: mockListDraftRevisions,
    getDraftRevision: mockGetDraftRevision,
    listDraftFindings: mockListDraftFindings,
    updateDraft: mockUpdateDraft,
    compileDraft: mockCompileDraft,
    cancelDraftJob: mockCancelDraftJob,
    retryDraftJob: mockRetryDraftJob,
    createDraftRevision: mockCreateDraftRevision,
    deleteDraft: mockDeleteDraft,
    restoreDraft: mockRestoreDraft,
    archiveDraft: mockArchiveDraft,
  };
});

function makeDraft(overrides: Partial<DraftSummary> = {}): DraftSummary {
  return {
    id: 42,
    vault_id: 7,
    vault_access: "write",
    title: "Q3 press release",
    mode: "compose",
    status: "draft",
    tier: "standard",
    lock_version: 3,
    current_revision_id: 100,
    active_job_id: null,
    input_count: 1,
    open_blocker_count: 0,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ready_at: null,
    ...overrides,
  };
}

function makeInput(overrides: Partial<DraftInput> = {}): DraftInput {
  return {
    id: 1,
    role: "manuscript",
    authority: "primary",
    as_of_date: null,
    original_name: "manuscript.docx",
    extension: "docx",
    media_type: null,
    size_bytes: 1234,
    content_sha256: "abc",
    parse_status: "ready",
    parse_error: null,
    parsed_char_count: 500,
    active_parse_job_id: null,
    last_parse_job_id: null,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function makeDetail(overrides: Partial<DraftDetail> = {}): DraftDetail {
  return {
    summary: makeDraft(),
    brief: {
      piece_type: "article",
      audience: "Local reporters",
      purpose: "Announce the Q3 results",
      tone: "clear and direct",
      target_words: 800,
      transformation_strength: "moderate",
      primary_input_id: null,
      must_include: [],
      must_avoid: [],
      preserve_quotes: true,
      preserve_numbers: true,
      preserve_uncertainty: true,
      drafting_priority: "balanced",
      additional_instructions: "",
    },
    inputs: [makeInput()],
    current_revision_summary: {
      id: 100,
      revision_no: 1,
      parent_revision_id: null,
      job_id: 9,
      source: "pipeline",
      content_sha256: "sha-current",
      fact_status: "passed",
      is_current: true,
      created_by: 1,
      created_at: "2026-01-01T00:00:00Z",
    },
    active_compile_job: null,
    revision_count: 1,
    evidence_count: 0,
    claim_counts_by_status: {},
    finding_counts_by_severity: {},
    ...overrides,
  };
}

function makeCapabilities(
  overrides: Partial<DraftRoomCapabilities> = {},
): DraftRoomCapabilities {
  return {
    enabled: true,
    modes: ["rewrite", "compose"],
    tiers: ["standard", "high_stakes", "sensitive"],
    piece_types: ["article"],
    transformation_strengths: ["light", "moderate", "substantial"],
    limits: { job_max_model_calls: 40, max_inputs: 20 },
    export_formats: ["md"],
    logical_model_modes: ["default"],
    default_logical_mode: "default",
    compile_start_stages: [
      "research",
      "outline",
      "draft",
      "lint",
      "copy",
      "standards",
      "fact",
    ],
    compile_stage_order: [
      "intake",
      "research",
      "outline",
      "draft",
      "lint",
      "copy",
      "standards",
      "fact",
      "assemble",
    ],
    prompt_bundle_version: "v1",
    editorial_gates_installed: true,
    compile_available: true,
    upload_available: true,
    findings_available: true,
    claims_available: true,
    evidence_available: true,
    ready_available: true,
    promote_available: true,
    ...overrides,
  };
}

function makeJob(overrides: Partial<DraftJob> = {}): DraftJob {
  return {
    id: 9,
    draft_id: 42,
    job_type: "compile",
    status: "completed",
    start_stage: "research",
    active_stage: null,
    progress_percent: 100,
    model_call_count: 5,
    max_model_calls: 40,
    retry_count: 0,
    parent_job_id: null,
    attempt_no: 1,
    compile_input_sha256: null,
    prompt_bundle_version: null,
    timeout_seconds: 600,
    cancel_requested_at: null,
    heartbeat_at: null,
    error_code: null,
    error_message: null,
    created_at: "2026-01-01T00:00:00Z",
    started_at: "2026-01-01T00:00:00Z",
    completed_at: "2026-01-01T00:05:00Z",
    ...overrides,
  };
}

const initialUiState = useDraftRoomUiStore.getState();

function renderWorkspace(
  props: Partial<React.ComponentProps<typeof DraftWorkspace>> = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const detail = props.detail ?? makeDetail();
  const draft = props.draft ?? detail.summary;
  const utils = render(
    <QueryClientProvider client={queryClient}>
      <DraftWorkspace
        draftId={42}
        draft={draft}
        detail={detail}
        capabilities={makeCapabilities()}
        vaultAccess="write"
        {...props}
      />
    </QueryClientProvider>,
  );
  return { ...utils, queryClient };
}

beforeEach(() => {
  useDraftRoomUiStore.setState(initialUiState, true);
  mockListDraftJobs
    .mockReset()
    .mockResolvedValue({ items: [makeJob()], total: 1, page: 1, per_page: 10 });
  mockGetDraftStages.mockReset().mockResolvedValue({
    items: [
      {
        id: 1,
        job_id: 9,
        stage: "research",
        attempt: 1,
        status: "completed",
        input_sha256: "a",
        artifact_sha256: "b",
        candidate_sha256: null,
        semantic_changed: false,
        prompt_id: null,
        prompt_version: null,
        prompt_sha256: null,
        model_name: null,
        temperature: null,
        input_tokens: null,
        output_tokens: null,
        error_code: null,
        error_message: null,
        started_at: null,
        completed_at: null,
        artifact: {},
        content_md: null,
      },
    ],
    total: 1,
    page: 1,
    per_page: 100,
  });
  mockListDraftRevisions.mockReset().mockResolvedValue({
    items: [
      {
        id: 100,
        revision_no: 1,
        parent_revision_id: null,
        job_id: 9,
        source: "pipeline",
        content_sha256: "sha-current",
        fact_status: "passed",
        is_current: true,
        created_by: 1,
        created_at: "2026-01-01T00:00:00Z",
      },
    ],
    total: 1,
    page: 1,
    per_page: 50,
  });
  mockGetDraftRevision.mockReset().mockResolvedValue({
    summary: {
      id: 100,
      revision_no: 1,
      parent_revision_id: null,
      job_id: 9,
      source: "pipeline",
      content_sha256: "sha-current",
      fact_status: "passed",
      is_current: true,
      created_by: 1,
      created_at: "2026-01-01T00:00:00Z",
    },
    content_md: "Original manuscript text.",
    sections: [],
    citations: [],
    qa_summary: {},
  });
  mockListDraftFindings
    .mockReset()
    .mockResolvedValue({ items: [], total: 0, page: 1, per_page: 100 });
  mockUpdateDraft.mockReset();
  mockCompileDraft.mockReset();
  mockCancelDraftJob.mockReset();
  mockRetryDraftJob.mockReset();
  mockCreateDraftRevision.mockReset();
  mockDeleteDraft.mockReset();
  mockRestoreDraft.mockReset();
  mockArchiveDraft.mockReset();
  vi.mocked(toast.success).mockClear();
  vi.mocked(toast.error).mockClear();
  vi.mocked(toast.info).mockClear();
});


describe("DraftWorkspace stepper (issue #1258)", () => {
  it("renders one draft stages stepper and no section tab bar", async () => {
    renderWorkspace();
    const nav = await screen.findByRole("navigation", { name: "Draft stages" });
    expect(screen.queryAllByRole("navigation", { name: "Draft stages" })).toHaveLength(1);
    expect(screen.queryByRole("navigation", { name: "Compile stages" })).toBeNull();
    expect(screen.queryByRole("navigation", { name: "Draft sections" })).toBeNull();

    const buttons = within(nav).getAllByRole("button");
    // 9 compile stages + one inserted Sources step.
    expect(buttons).toHaveLength(10);
    const names = buttons.map((b) => b.getAttribute("aria-label") ?? b.textContent ?? "");
    const assignmentIndexes = names
      .map((name, i) => (/^Assignment/.test(name) ? i : -1))
      .filter((i) => i >= 0);
    expect(assignmentIndexes).toHaveLength(1);
    const sourcesIndex = names.findIndex((name) => /^Sources\b/.test(name));
    expect(sourcesIndex).toBe(assignmentIndexes[0] + 1);
    for (const stage of ["Research", "Outline", "Draft", "Lint", "Copy", "Standards", "Fact", "Assemble"]) {
      expect(names.some((name) => name.startsWith(stage))).toBe(true);
    }
    // No tab (role=tab) for any stage label outside the inspector.
    expect(screen.queryAllByRole("tab")).toHaveLength(0);
  });

  it("selecting a stage step shows its artifact in the main pane", async () => {
    const user = userEvent.setup();
    renderWorkspace();
    const nav = await screen.findByRole("navigation", { name: "Draft stages" });
    const research = within(nav).getByRole("button", { name: /^Research,/ });
    await user.click(research);
    expect(research).toHaveAttribute("aria-current", "step");
    expect(useDraftRoomUiStore.getState().workspaceTab).toBe("research");
    const region = await screen.findByRole("region", { name: "Research step" });
    expect(within(region).getByTestId("stage-artifact")).toHaveTextContent("research");
  });

  it("stages without a former tab still show their artifact", async () => {
    const user = userEvent.setup();
    // AMEND (issue #1258): the shared harness returns only a `research`
    // attempt; lint/assemble need their own attempts for findLatestStage
    // to render an artifact (fixture correction, CHECK_WRONG).
    mockGetDraftStages.mockReset().mockResolvedValue({
      items: ["lint", "assemble"].map((stage, i) => ({
        id: 10 + i,
        job_id: 9,
        stage,
        attempt: 1,
        status: "completed",
        input_sha256: "a",
        artifact_sha256: "b",
        candidate_sha256: null,
        semantic_changed: false,
        prompt_id: null,
        prompt_version: null,
        prompt_sha256: null,
        model_name: null,
        temperature: null,
        input_tokens: null,
        output_tokens: null,
        error_code: null,
        error_message: null,
        started_at: null,
        completed_at: null,
        artifact: {},
        content_md: null,
      })),
      total: 2,
      page: 1,
      per_page: 100,
    });
    renderWorkspace();
    const nav = await screen.findByRole("navigation", { name: "Draft stages" });
    await user.click(within(nav).getByRole("button", { name: /^Lint,/ }));
    expect(useDraftRoomUiStore.getState().workspaceTab).toBe("lint");
    const lintRegion = await screen.findByRole("region", { name: "Lint step" });
    expect(within(lintRegion).getByTestId("stage-artifact")).toHaveTextContent("lint");

    await user.click(within(nav).getByRole("button", { name: /^Assemble,/ }));
    expect(useDraftRoomUiStore.getState().workspaceTab).toBe("assemble");
    const assembleRegion = await screen.findByRole("region", { name: "Assemble step" });
    expect(within(assembleRegion).getByTestId("stage-artifact")).toHaveTextContent("assemble");
  });

  it("setup and draft steps render their panels", async () => {
    const user = userEvent.setup();
    renderWorkspace();
    const nav = await screen.findByRole("navigation", { name: "Draft stages" });
    // Visit Sources first so the Assignment click below can actually fail
    // if the intake branch stops selecting the assignment tab (the store
    // default is already "assignment").
    await user.click(within(nav).getByRole("button", { name: /^Sources\b/ }));
    expect(useDraftRoomUiStore.getState().workspaceTab).toBe("sources");
    expect(await screen.findByTestId("source-list")).toBeInTheDocument();

    await user.click(within(nav).getByRole("button", { name: /^Assignment,/ }));
    expect(useDraftRoomUiStore.getState().workspaceTab).toBe("assignment");
    expect(await screen.findByTestId("assignment-form")).toBeInTheDocument();

    await user.click(within(nav).getByRole("button", { name: /^Draft,/ }));
    expect(useDraftRoomUiStore.getState().workspaceTab).toBe("draft");
    expect(await screen.findByRole("textbox", { name: "Draft content" })).toBeInTheDocument();
  });
});
