import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useNavigationGuardStore } from "@/stores/useNavigationGuardStore";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The shared highlighter's loader is mocked to reject so the preview fallback
// path is deterministic — the plain-text branch must show the content unchanged.
vi.mock("@/lib/highlighter", () => ({
  loadHighlighter: vi.fn(async () => {
    throw new Error("shiki unavailable in canvas tests");
  }),
}));

const {
  getCanvasArtifactMock,
  listCanvasVersionsMock,
  getCanvasVersionMock,
  saveCanvasVersionMock,
  restoreCanvasVersionMock,
  editCanvasRangeMock,
  downloadCanvasVersionMock,
  exportCanvasManifestMock,
} = vi.hoisted(() => ({
  getCanvasArtifactMock: vi.fn(),
  listCanvasVersionsMock: vi.fn(),
  getCanvasVersionMock: vi.fn(),
  saveCanvasVersionMock: vi.fn(),
  restoreCanvasVersionMock: vi.fn(),
  editCanvasRangeMock: vi.fn(),
  downloadCanvasVersionMock: vi.fn(),
  exportCanvasManifestMock: vi.fn(),
}));

const { useCanvasCapabilitiesMock } = vi.hoisted(() => ({
  useCanvasCapabilitiesMock: vi.fn(),
}));

vi.mock("@/hooks/useCanvasCapabilities", () => ({
  useCanvasCapabilities: useCanvasCapabilitiesMock,
}));

vi.mock("@/lib/api/canvas", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api/canvas")>("@/lib/api/canvas");
  return {
    ...actual,
    getCanvasArtifact: getCanvasArtifactMock,
    listCanvasVersions: listCanvasVersionsMock,
    getCanvasVersion: getCanvasVersionMock,
    saveCanvasVersion: saveCanvasVersionMock,
    restoreCanvasVersion: restoreCanvasVersionMock,
    editCanvasRange: editCanvasRangeMock,
    downloadCanvasVersion: downloadCanvasVersionMock,
    exportCanvasManifest: exportCanvasManifestMock,
  };
});

// Radix Select cannot open in jsdom (no pointer capture) — module-mock it so
// SelectItem clicks call onValueChange (established pattern, see
// DraftRevisionDiff.test.tsx). CanvasCompare is the only ui/select consumer
// in this tree.
vi.mock("@/components/ui/select", async () => {
  const React = await import("react");
  type OnValueChange = (value: string) => void;
  const SelectCtx = React.createContext<OnValueChange>(() => {});

  function Select({
    onValueChange,
    children,
  }: {
    value?: string;
    onValueChange?: OnValueChange;
    children?: React.ReactNode;
  }) {
    return React.createElement(SelectCtx.Provider, { value: onValueChange ?? (() => {}) }, children);
  }
  function SelectTrigger({ id, children }: { id?: string; children?: React.ReactNode }) {
    return React.createElement("div", { "data-testid": id }, children);
  }
  function SelectValue({ placeholder }: { placeholder?: string }) {
    return React.createElement("span", null, placeholder);
  }
  function SelectContent({ children }: { children?: React.ReactNode }) {
    return React.createElement("div", null, children);
  }
  function SelectItem({ value, children }: { value: string; children?: React.ReactNode }) {
    const onValueChange = React.useContext(SelectCtx);
    return React.createElement(
      "button",
      { type: "button", onClick: () => onValueChange(value) },
      children
    );
  }
  return { Select, SelectTrigger, SelectValue, SelectContent, SelectItem };
});

import CanvasPage from "./CanvasPage";
import type { CanvasArtifact, CanvasVersion, CanvasVersionSummary } from "@/lib/api/canvas";

// =============================================================================
// Fixtures
// =============================================================================

const V1_CONTENT = "def hello():\n    print('v1')\n";
const V2_CONTENT = "def hello():\n    print('v2')\n";

const ARTIFACT_V2: CanvasArtifact = {
  artifact_uid: "cav_test1",
  session_id: 7,
  message_id: 42,
  turn_id: "turn-1",
  kind: "code",
  name: "demo.py",
  language: "python",
  current_version_no: 2,
  source_refs: [{ source_id: "s1", title: "a.pdf" }],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
};

function makeVersion(no: number, content: string, origin: CanvasVersion["origin"], name: string | null = null): CanvasVersion {
  return {
    version_no: no,
    name,
    origin,
    model_edit: null,
    content_sha256: `sha-${no}`,
    created_at: `2026-01-0${no}T00:00:00Z`,
    content,
  };
}

function makeSummary(no: number, origin: CanvasVersionSummary["origin"], name: string | null = null): CanvasVersionSummary {
  const { content: _content, ...summary } = makeVersion(no, `content-${no}`, origin, name);
  return summary;
}

const VERSION_SUMMARIES = [makeSummary(1, "created"), makeSummary(2, "user_edit")];

function mockHappyPath(options: { artifact?: CanvasArtifact; versions?: CanvasVersionSummary[] } = {}) {
  const artifact = options.artifact ?? ARTIFACT_V2;
  const currentContent = artifact === ARTIFACT_V2 ? V2_CONTENT : `content-v${artifact.current_version_no}`;
  getCanvasArtifactMock.mockResolvedValue({
    artifact,
    version: makeVersion(artifact.current_version_no, currentContent, "user_edit"),
  });
  listCanvasVersionsMock.mockResolvedValue({ versions: options.versions ?? VERSION_SUMMARIES });
}

function makeStatusError(status: number, detail: string): Error {
  const error = new Error(detail);
  (error as unknown as { status?: number }).status = status;
  (error as unknown as { originalError?: unknown }).originalError = {
    response: { status, data: { detail } },
  };
  return error;
}

const storage = new Map<string, string>();

function renderCanvasPage(initialEntry = "/chat/7/canvas/cav_test1") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/chat/:sessionId/canvas/:artifactUid" element={<CanvasPage />} />
          <Route path="/chat/:sessionId" element={<div data-testid="chat-home" />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

beforeEach(() => {
  useCanvasCapabilitiesMock.mockReset().mockReturnValue({
    data: { enabled: true },
    isLoading: false,
    isError: false,
  });
  storage.clear();
  vi.mocked(localStorage.getItem).mockImplementation((key: string) => storage.get(key) ?? null);
  vi.mocked(localStorage.setItem).mockImplementation((key: string, value: string) => {
    storage.set(key, value);
  });
  vi.mocked(localStorage.removeItem).mockImplementation((key: string) => {
    storage.delete(key);
  });
  getCanvasArtifactMock.mockReset();
  listCanvasVersionsMock.mockReset();
  getCanvasVersionMock.mockReset();
  saveCanvasVersionMock.mockReset();
  restoreCanvasVersionMock.mockReset();
  editCanvasRangeMock.mockReset();
  downloadCanvasVersionMock.mockReset();
  exportCanvasManifestMock.mockReset();
});

afterEach(() => {
  cleanup();
});

// =============================================================================
// Rendering, rail, badges, keyboard
// =============================================================================

describe("CanvasPage rendering", () => {
  it("renders the header, editor content, and version rail with origin badge labels", async () => {
    mockHappyPath();
    renderCanvasPage();

    expect(await screen.findByRole("heading", { name: "demo.py" })).toBeInTheDocument();
    const editor = await screen.findByLabelText("Canvas content editor");
    expect(editor).toHaveValue(V2_CONTENT);

    const railButtons = screen.getAllByTestId("canvas-version-button");
    expect(railButtons).toHaveLength(2);

    const badges = screen.getAllByTestId("canvas-origin-badge");
    expect(badges.map((badge) => badge.textContent)).toEqual(["Created", "Edited"]);

    expect(screen.getByText("Version 1")).toBeInTheDocument();
    expect(screen.getByText("Version 2")).toBeInTheDocument();
    expect(screen.getByText("Current")).toBeInTheDocument();
  });

  it("shows a loading skeleton while the artifact loads", () => {
    getCanvasArtifactMock.mockReturnValue(new Promise(() => {}));
    renderCanvasPage();
    expect(screen.getByTestId("canvas-skeleton")).toBeInTheDocument();
  });

  it("uses responsive stacking classes (rail above editor on narrow widths)", async () => {
    mockHappyPath();
    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");

    const layout = screen.getByTestId("canvas-layout");
    expect(layout.className).toContain("flex-col");
    expect(layout.className).toContain("lg:flex-row");
    expect(screen.getByTestId("canvas-version-rail").className).toContain("lg:w-72");
  });

  it("keyboard: version buttons are focusable and Enter activates selection", async () => {
    mockHappyPath();
    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");

    const user = userEvent.setup();
    const firstVersion = screen.getAllByTestId("canvas-version-button")[0];
    firstVersion.focus();
    expect(firstVersion).toHaveFocus();
    await user.keyboard("{Enter}");

    await waitFor(() =>
      expect(screen.getByTestId("canvas-readonly-notice")).toHaveTextContent(
        "Viewing version 1 (read-only)"
      )
    );
  });

  it("renders the not-found first-use page with a link back to chat on 404", async () => {
    getCanvasArtifactMock.mockRejectedValue(makeStatusError(404, "canvas_not_found"));
    renderCanvasPage();

    expect(await screen.findByText("This canvas could not be found")).toBeInTheDocument();
    const backLink = screen.getByRole("link", { name: "Back to chat" });
    expect(backLink).toHaveAttribute("href", "/chat/7");
  });

  it("renders an error retry state for other failures", async () => {
    getCanvasArtifactMock.mockRejectedValue(makeStatusError(500, "boom"));
    renderCanvasPage();

    expect(await screen.findByText("Could not load this canvas")).toBeInTheDocument();
    expect(screen.getByText("boom")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(getCanvasArtifactMock).toHaveBeenCalledTimes(2));
  });

  it("shows the honest disabled banner when the capability is off (content still loads)", async () => {
    mockHappyPath();
    useCanvasCapabilitiesMock.mockReturnValue({
      data: { enabled: false },
      isLoading: false,
      isError: false,
    });
    renderCanvasPage();

    expect(await screen.findByTestId("canvas-disabled-banner")).toHaveTextContent(
      "Canvas is disabled on this server"
    );
    // The page stays honest, not a redirect: content still renders.
    expect(await screen.findByLabelText("Canvas content editor")).toHaveValue(V2_CONTENT);
  });

  it("shows the disabled banner when capabilities fail with a 503 canvas_disabled", async () => {
    mockHappyPath();
    const error = new Error("canvas_disabled");
    (error as unknown as { status?: number }).status = 503;
    useCanvasCapabilitiesMock.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error,
    });
    renderCanvasPage();

    expect(await screen.findByTestId("canvas-disabled-banner")).toBeInTheDocument();
  });
});

// =============================================================================
// Save flow (new version appears; named version)
// =============================================================================

describe("CanvasPage save flow", () => {
  it("saving appends a new version that appears in the rail", async () => {
    const newContent = "def hello():\n    print('v3')\n";
    const artifactV3 = { ...ARTIFACT_V2, current_version_no: 3, updated_at: "2026-01-03T00:00:00Z" };

    getCanvasArtifactMock
      .mockResolvedValueOnce({ artifact: ARTIFACT_V2, version: makeVersion(2, V2_CONTENT, "user_edit") })
      .mockResolvedValueOnce({ artifact: artifactV3, version: makeVersion(3, newContent, "user_edit") });
    listCanvasVersionsMock
      .mockResolvedValueOnce({ versions: VERSION_SUMMARIES })
      .mockResolvedValueOnce({
        versions: [...VERSION_SUMMARIES, makeSummary(3, "user_edit")],
      });
    saveCanvasVersionMock.mockResolvedValue(makeVersion(3, newContent, "user_edit"));

    renderCanvasPage();
    const editor = await screen.findByLabelText("Canvas content editor");
    fireEvent.change(editor, { target: { value: newContent } });

    const saveButton = screen.getByTestId("canvas-save-button");
    expect(saveButton).toBeEnabled();
    fireEvent.click(saveButton);

    await waitFor(() =>
      expect(saveCanvasVersionMock).toHaveBeenCalledWith("cav_test1", {
        content: newContent,
        base_version_no: 2,
        force: false,
      })
    );
    await waitFor(() => expect(screen.getByText("Version 3")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByLabelText("Canvas content editor")).toHaveValue(newContent));
  });

  it("sends the optional name for a named version", async () => {
    const newContent = "def hello():\n    print('named')\n";
    getCanvasArtifactMock.mockResolvedValue({
      artifact: ARTIFACT_V2,
      version: makeVersion(2, V2_CONTENT, "user_edit"),
    });
    listCanvasVersionsMock.mockResolvedValue({ versions: VERSION_SUMMARIES });
    saveCanvasVersionMock.mockResolvedValue(makeVersion(3, newContent, "user_edit", "Post fix"));

    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    fireEvent.change(screen.getByLabelText("Canvas content editor"), { target: { value: newContent } });
    fireEvent.change(screen.getByLabelText("Version name"), { target: { value: "Post fix" } });
    fireEvent.click(screen.getByTestId("canvas-save-button"));

    await waitFor(() =>
      expect(saveCanvasVersionMock).toHaveBeenCalledWith("cav_test1", {
        content: newContent,
        name: "Post fix",
        base_version_no: 2,
        force: false,
      })
    );
  });

  it("disables Save while the editor is clean", async () => {
    mockHappyPath();
    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    expect(screen.getByTestId("canvas-save-button")).toBeDisabled();
  });
});

// =============================================================================
// Restore
// =============================================================================

describe("CanvasPage restore", () => {
  it("restoring an old version appends a restored version via the confirm dialog", async () => {
    const artifactV3 = { ...ARTIFACT_V2, current_version_no: 3 };
    getCanvasArtifactMock
      .mockResolvedValueOnce({ artifact: ARTIFACT_V2, version: makeVersion(2, V2_CONTENT, "user_edit") })
      .mockResolvedValueOnce({ artifact: artifactV3, version: makeVersion(3, V1_CONTENT, "restore") });
    getCanvasVersionMock.mockResolvedValue(makeVersion(1, V1_CONTENT, "created"));
    listCanvasVersionsMock
      .mockResolvedValue({ versions: [makeSummary(1, "created"), makeSummary(2, "user_edit")] })
      .mockResolvedValue({
        versions: [makeSummary(1, "created"), makeSummary(2, "user_edit"), makeSummary(3, "restore")],
      });
    restoreCanvasVersionMock.mockResolvedValue(makeVersion(3, V1_CONTENT, "restore"));

    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");

    fireEvent.click(screen.getAllByTestId("canvas-version-button")[0]);
    await waitFor(() =>
      expect(screen.getByTestId("canvas-readonly-notice")).toHaveTextContent("Viewing version 1")
    );

    fireEvent.click(screen.getByTestId("canvas-restore-button"));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));

    await waitFor(() =>
      expect(restoreCanvasVersionMock).toHaveBeenCalledWith("cav_test1", {
        version_no: 1,
        base_version_no: 2,
      })
    );
    await waitFor(() => expect(screen.getByText("Version 3")).toBeInTheDocument());
    await waitFor(() =>
      expect(screen.getByLabelText("Canvas content editor")).toHaveValue(V1_CONTENT)
    );
    // Origin badge for the appended restore version uses the human label.
    const badges = screen.getAllByTestId("canvas-origin-badge");
    expect(badges.map((badge) => badge.textContent)).toEqual(["Created", "Edited", "Restored"]);
  });
});

// =============================================================================
// Compare (real diffLines output)
// =============================================================================

describe("CanvasPage compare tab", () => {
  it("renders real diffLines rows with expected removed and added lines", async () => {
    mockHappyPath();
    getCanvasVersionMock.mockImplementation(async (_uid: string, versionNo: number) =>
      makeVersion(versionNo, versionNo === 1 ? V1_CONTENT : V2_CONTENT, "user_edit")
    );

    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    // Radix tabs activate on pointer-down (not click) — userEvent fires the
    // full pointer sequence.
    const user = userEvent.setup();
    await user.click(screen.getByRole("tab", { name: "Compare tab" }));

    const rows = await screen.findAllByTestId("canvas-diff-row");
    const removed = rows.filter((row) => row.dataset.diffKind === "removed");
    const added = rows.filter((row) => row.dataset.diffKind === "added");
    // Rows carry the gutter marker + sr-only legend prefix; assert the real
    // diffLines line text is present in the removed/added rows respectively.
    expect(removed.map((row) => row.textContent)).toEqual([
      expect.stringContaining("print('v1')"),
    ]);
    expect(added.map((row) => row.textContent)).toEqual([
      expect.stringContaining("print('v2')"),
    ]);
    expect(removed[0].textContent).not.toContain("print('v2')");
    expect(added[0].textContent).not.toContain("print('v1')");
  });
});

// =============================================================================
// Downloads (exact blob bytes) + export manifest
// =============================================================================


describe("CanvasPage downloads", () => {
  it("downloads the selected version and compares blob BYTES to the version content", async () => {
    mockHappyPath();
    downloadCanvasVersionMock.mockResolvedValue({
      blob: new Blob([V2_CONTENT], { type: "text/plain" }),
      filename: "demo.py",
    });
    const capturedBlobs: Blob[] = [];
    const createObjectURL = vi.fn((blob: Blob) => {
      capturedBlobs.push(blob);
      return "blob:download-url";
    });
    const revokeObjectURL = vi.fn();
    Object.defineProperty(URL, "createObjectURL", { value: createObjectURL, writable: true });
    Object.defineProperty(URL, "revokeObjectURL", { value: revokeObjectURL, writable: true });
    const anchorClick = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    fireEvent.click(screen.getByTestId("canvas-download-button"));

    await waitFor(() => expect(downloadCanvasVersionMock).toHaveBeenCalledWith("cav_test1", 2));
    await waitFor(() => expect(capturedBlobs).toHaveLength(1));
    // N-25: byte-level compare via arrayBuffer, not text() decoding. Plain
    // arrays because Uint8Array toEqual can false-fail across realms in jsdom.
    const expected = new TextEncoder().encode(V2_CONTENT);
    const actual = new Uint8Array(await capturedBlobs[0].arrayBuffer());
    expect(Array.from(actual)).toEqual(Array.from(expected));
    const anchor = anchorClick.mock.instances[0] as HTMLAnchorElement;
    expect(anchor.download).toBe("demo.py");
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:download-url");
    anchorClick.mockRestore();
  });

  it("exports a manifest JSON containing all required fields", async () => {
    mockHappyPath();
    exportCanvasManifestMock.mockResolvedValue({
      artifact_uid: "cav_test1",
      kind: "code",
      name: "demo.py",
      language: "python",
      version_no: 2,
      version_name: null,
      content: V2_CONTENT,
      content_sha256: "sha-2",
      source_refs: [{ source_id: "s1", title: "a.pdf" }],
      session_id: 7,
      turn_id: "turn-1",
      message_id: 42,
      exported_at: "2026-09-06T00:00:00Z",
    });
    const capturedBlobs: Blob[] = [];
    Object.defineProperty(URL, "createObjectURL", {
      value: vi.fn((blob: Blob) => {
        capturedBlobs.push(blob);
        return "blob:manifest-url";
      }),
      writable: true,
    });
    Object.defineProperty(URL, "revokeObjectURL", { value: vi.fn(), writable: true });
    const anchorClick = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    fireEvent.click(screen.getByTestId("canvas-export-manifest-button"));

    await waitFor(() => expect(exportCanvasManifestMock).toHaveBeenCalledWith("cav_test1", 2));
    await waitFor(() => expect(capturedBlobs).toHaveLength(1));
    const manifest = JSON.parse(await capturedBlobs[0].text());
    expect(manifest).toMatchObject({
      artifact_uid: "cav_test1",
      kind: "code",
      name: "demo.py",
      language: "python",
      version_no: 2,
      version_name: null,
      content: V2_CONTENT,
      content_sha256: "sha-2",
      source_refs: [{ source_id: "s1", title: "a.pdf" }],
      session_id: 7,
      turn_id: "turn-1",
      message_id: 42,
      exported_at: "2026-09-06T00:00:00Z",
    });
    const anchor = anchorClick.mock.instances[0] as HTMLAnchorElement;
    expect(anchor.download).toBe("demo-py-v2-manifest.json");
    anchorClick.mockRestore();
  });

  // N-24: exporting while viewing a historical version must target THAT
  // version, not the artifact's current one.
  it("exports the selected historical version's manifest", async () => {
    mockHappyPath();
    exportCanvasManifestMock.mockResolvedValue({
      artifact_uid: "cav_test1",
      kind: "code",
      name: "demo.py",
      language: "python",
      version_no: 1,
      version_name: null,
      content: V1_CONTENT,
      content_sha256: "sha-1",
      source_refs: [],
      session_id: 7,
      turn_id: "turn-1",
      message_id: 42,
      exported_at: "2026-09-06T00:00:00Z",
    });
    getCanvasVersionMock.mockResolvedValue(makeVersion(1, V1_CONTENT, "created"));
    const capturedBlobs: Blob[] = [];
    Object.defineProperty(URL, "createObjectURL", {
      value: vi.fn((blob: Blob) => {
        capturedBlobs.push(blob);
        return "blob:manifest-url";
      }),
      writable: true,
    });
    Object.defineProperty(URL, "revokeObjectURL", { value: vi.fn(), writable: true });
    const anchorClick = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    fireEvent.click(screen.getAllByTestId("canvas-version-button")[0]);
    await waitFor(() =>
      expect(screen.getByTestId("canvas-readonly-notice")).toHaveTextContent("Viewing version 1")
    );

    fireEvent.click(screen.getByTestId("canvas-export-manifest-button"));

    await waitFor(() => expect(exportCanvasManifestMock).toHaveBeenCalledWith("cav_test1", 1));
    await waitFor(() => expect(capturedBlobs).toHaveLength(1));
    const manifest = JSON.parse(await capturedBlobs[0].text());
    expect(manifest.version_no).toBe(1);
    expect(manifest.content).toBe(V1_CONTENT);
    const anchor = anchorClick.mock.instances[0] as HTMLAnchorElement;
    expect(anchor.download).toBe("demo-py-v1-manifest.json");
    anchorClick.mockRestore();
  });
});

// =============================================================================
// Preview (bounded support)
// =============================================================================

describe("CanvasPage preview tab", () => {
  it("falls back to plain text and keeps the content unchanged when the renderer fails", async () => {
    mockHappyPath();
    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    const user = userEvent.setup();
    await user.click(screen.getByRole("tab", { name: "Preview tab" }));

    // The loader is mocked to reject — the plain-text fallback branch must
    // render the version content verbatim (source of truth is the content string).
    const preview = await waitFor(() => screen.getByTestId("canvas-preview-plain"));
    expect(preview.textContent).toContain("def hello():");
    expect(preview.textContent).toContain("print('v2')");
  });

  it("shows the explicit unsupported-format label for unknown kinds", async () => {
    mockHappyPath({
      artifact: { ...ARTIFACT_V2, kind: "spreadsheet" as unknown as CanvasArtifact["kind"] },
    });
    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    const user = userEvent.setup();
    await user.click(screen.getByRole("tab", { name: "Preview tab" }));

    expect(
      await screen.findByText("Preview not supported for this format")
    ).toBeInTheDocument();
  });
});

// =============================================================================
// Targeted model edit from textarea selection
// =============================================================================

describe("CanvasPage edit-range cancel (issue #509)", () => {
  it("stop aborts an in-flight model edit, keeps the dialog open, adds no version", async () => {
    mockHappyPath();
    let capturedSignal: AbortSignal | undefined;
    let rejectPending!: (err: unknown) => void;
    editCanvasRangeMock.mockImplementationOnce(
      (_uid: string, _payload: unknown, signal?: AbortSignal) => {
        capturedSignal = signal;
        return new Promise((_resolve, reject) => {
          rejectPending = reject;
        });
      }
    );

    renderCanvasPage();
    const editor = (await screen.findByLabelText("Canvas content editor")) as HTMLTextAreaElement;
    editor.setSelectionRange(13, 20);
    fireEvent.select(editor);
    fireEvent.click(screen.getByTestId("canvas-edit-selection-button"));
    fireEvent.change(await screen.findByLabelText("Model edit instruction"), {
      target: { value: "Change the print" },
    });
    const versionCallsBefore = listCanvasVersionsMock.mock.calls.length;
    fireEvent.click(screen.getByTestId("canvas-edit-range-apply"));

    expect(await screen.findByText("Applying…")).toBeInTheDocument();
    expect(capturedSignal).toBeInstanceOf(AbortSignal);

    fireEvent.click(screen.getByTestId("canvas-edit-range-stop"));
    rejectPending(Object.assign(new Error("canceled"), { code: "ERR_CANCELED", name: "CanceledError" }));

    await waitFor(() => expect(screen.queryByText("Applying…")).not.toBeInTheDocument());
    // Cancellation is not a failure: the dialog stays open with the
    // instruction intact, no conflict banner, no error alert, and the
    // version history is not refetched (nothing was appended).
    expect(screen.getByTestId("canvas-edit-range-apply")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByTestId("canvas-conflict-banner")).not.toBeInTheDocument();
    expect(listCanvasVersionsMock).toHaveBeenCalledTimes(versionCallsBefore);
  });
});

describe("CanvasPage edit selection with model", () => {
  async function submitSelection(start: number, end: number) {
    const editor = (await screen.findByLabelText("Canvas content editor")) as HTMLTextAreaElement;
    editor.setSelectionRange(start, end);
    fireEvent.select(editor);
    fireEvent.click(screen.getByTestId("canvas-edit-selection-button"));
    fireEvent.change(await screen.findByLabelText("Model edit instruction"), {
      target: { value: "Replace selected lines" },
    });
    fireEvent.click(screen.getByTestId("canvas-edit-range-apply"));
  }

  it("preserves the line after a selected newline when reopening, downloading, and restoring (#1405)", async () => {
    const originalContent = "replace me\nkeep this 🦊\n";
    const expectedContent = "replacement\nkeep this 🦊\n";
    const original = makeVersion(2, originalContent, "user_edit");
    const versions = [original];
    const current = () => versions[versions.length - 1];
    getCanvasArtifactMock.mockImplementation(async () => ({
      artifact: { ...ARTIFACT_V2, current_version_no: current().version_no },
      version: current(),
    }));
    listCanvasVersionsMock.mockImplementation(async () => ({ versions }));
    getCanvasVersionMock.mockImplementation(async (_uid: string, versionNo: number) =>
      versions.find((version) => version.version_no === versionNo)
    );
    editCanvasRangeMock.mockImplementation(async (_uid, { start_line, end_line }) => {
      const lines = current().content.split("\n");
      lines.splice(start_line - 1, end_line - start_line + 1, "replacement");
      const updated = makeVersion(3, lines.join("\n"), "model_edit");
      versions.push(updated);
      return updated;
    });
    downloadCanvasVersionMock.mockImplementation(async (_uid: string, versionNo: number) => ({
      blob: new Blob([versions.find((version) => version.version_no === versionNo)?.content ?? ""]),
      filename: "demo.py",
    }));
    restoreCanvasVersionMock.mockImplementation(async () => {
      const restored = makeVersion(4, original.content, "restore");
      versions.push(restored);
      return restored;
    });

    const firstMount = renderCanvasPage();
    await submitSelection(0, originalContent.indexOf("\n") + 1);
    await waitFor(() => expect(editCanvasRangeMock).toHaveBeenCalledWith(
      "cav_test1",
      { start_line: 1, end_line: 1, instruction: "Replace selected lines", base_version_no: 2 },
      expect.any(AbortSignal),
    ));
    await waitFor(() => expect(screen.getByLabelText("Canvas content editor")).toHaveValue(expectedContent));
    firstMount.unmount();

    const createObjectURL = vi.fn((_blob: Blob) => "blob:canvas-version");
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL = createObjectURL;
      static revokeObjectURL = vi.fn();
    });
    const clickDownload = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    try {
      renderCanvasPage();
      expect(await screen.findByLabelText("Canvas content editor")).toHaveValue(expectedContent);
      fireEvent.click(screen.getByTestId("canvas-download-button"));
      await waitFor(() => expect(createObjectURL).toHaveBeenCalledOnce());
      expect(downloadCanvasVersionMock).toHaveBeenCalledWith("cav_test1", 3);
      const downloaded = await createObjectURL.mock.calls[0][0].arrayBuffer();
      expect(Array.from(new Uint8Array(downloaded))).toEqual(Array.from(new TextEncoder().encode(expectedContent)));

      fireEvent.click(screen.getAllByTestId("canvas-version-button")[0]);
      await waitFor(() => expect(screen.getByTestId("canvas-readonly-notice")).toHaveTextContent("Viewing version 2"));
      await waitFor(() => expect(screen.getByLabelText("Canvas content editor")).toHaveValue(originalContent));
      expect(getCanvasVersionMock).toHaveBeenCalledWith("cav_test1", 2);
      expect(versions[0]).toMatchObject({ version_no: 2, content_sha256: "sha-2", content: originalContent });

      fireEvent.click(screen.getByTestId("canvas-restore-button"));
      fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
      await waitFor(() => expect(restoreCanvasVersionMock).toHaveBeenCalledWith("cav_test1", {
        version_no: 2, base_version_no: 3,
      }));
      await waitFor(() => expect(screen.getByLabelText("Canvas content editor")).toHaveValue(originalContent));
      expect(versions.map(({ version_no }) => version_no)).toEqual([2, 3, 4]);
    } finally {
      clickDownload.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it.each([
    ["Unicode before a newline", "🦊 first\nsecond", 0, "🦊 first\n".length, 1, 1],
    ["newline only", "first\nsecond", 5, 6, 1, 1],
    ["past a newline", "first\nsecond", 0, 7, 1, 2],
    ["inside a line", "first\nsecond", 7, 9, 2, 2],
    ["terminal newline at EOF", "first\nsecond\n", 6, 13, 2, 2],
    ["EOF without a newline", "first\nsecond", 6, 12, 2, 2],
  ])("reports inclusive lines for %s (#1405)", async (_label, content, start, end, startLine, endLine) => {
    mockHappyPath();
    getCanvasArtifactMock.mockResolvedValue({ artifact: ARTIFACT_V2, version: makeVersion(2, content, "user_edit") });
    editCanvasRangeMock.mockResolvedValue(makeVersion(3, content, "model_edit"));
    renderCanvasPage();

    await submitSelection(start, end);
    await waitFor(() => expect(editCanvasRangeMock).toHaveBeenCalledWith(
      "cav_test1",
      { start_line: startLine, end_line: endLine, instruction: "Replace selected lines", base_version_no: 2 },
      expect.any(AbortSignal),
    ));
  });

  it("sends the selection's 1-based line range and instruction to edit-range", async () => {
    const editedContent = "def hello():\n    print('edited')\n";
    const artifactV3 = { ...ARTIFACT_V2, current_version_no: 3 };
    editCanvasRangeMock.mockResolvedValue({
      ...makeVersion(3, editedContent, "model_edit"),
      model_edit: { start_line: 2, end_line: 2, instruction: "Change the print", base_version_no: 2 },
    });
    getCanvasArtifactMock
      .mockResolvedValueOnce({ artifact: ARTIFACT_V2, version: makeVersion(2, V2_CONTENT, "user_edit") })
      .mockResolvedValueOnce({
        artifact: artifactV3,
        version: { ...makeVersion(3, editedContent, "model_edit"), model_edit: { start_line: 2, end_line: 2, instruction: "Change the print", base_version_no: 2 } },
      });
    listCanvasVersionsMock
      .mockResolvedValueOnce({ versions: VERSION_SUMMARIES })
      .mockResolvedValueOnce({
        versions: [...VERSION_SUMMARIES, makeSummary(3, "model_edit")],
      });

    renderCanvasPage();
    const editor = (await screen.findByLabelText("Canvas content editor")) as HTMLTextAreaElement;

    // Select part of line 2 ("    print('v2')") without dirtying the editor.
    editor.setSelectionRange(13, 20);
    fireEvent.select(editor);

    const editButton = screen.getByTestId("canvas-edit-selection-button");
    expect(editButton).toBeEnabled();
    fireEvent.click(editButton);

    fireEvent.change(await screen.findByLabelText("Model edit instruction"), {
      target: { value: "Change the print" },
    });
    fireEvent.click(screen.getByTestId("canvas-edit-range-apply"));

    await waitFor(() =>
      expect(editCanvasRangeMock).toHaveBeenCalledWith(
        "cav_test1",
        {
          start_line: 2,
          end_line: 2,
          instruction: "Change the print",
          base_version_no: 2,
        },
        expect.any(AbortSignal)
      )
    );
    await waitFor(() =>
      expect(screen.getByLabelText("Canvas content editor")).toHaveValue(editedContent)
    );
  });

  it("stays disabled without a selection", async () => {
    mockHappyPath();
    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    expect(screen.getByTestId("canvas-edit-selection-button")).toBeDisabled();
  });
});

// ===========================================================================
// F-07: navigate-with-dirty guard (beforeunload + confirmLeave + anchor capture)
// ===========================================================================

const DIRTY_SUFFIX = " // unsaved change";

describe("CanvasPage navigate-with-dirty guard", () => {
  function makeDirty(): void {
    const editor = screen.getByLabelText("Canvas content editor") as HTMLTextAreaElement;
    fireEvent.change(editor, { target: { value: editor.value + DIRTY_SUFFIX } });
  }

  function dispatchBeforeUnload(): boolean {
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  }

  it("registers confirmLeave and blocks beforeunload while dirty", async () => {
    mockHappyPath();
    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    expect(useNavigationGuardStore.getState().confirmLeave).toBeNull();
    expect(dispatchBeforeUnload()).toBe(false);

    makeDirty();
    const confirmLeave = useNavigationGuardStore.getState().confirmLeave;
    expect(confirmLeave).not.toBeNull();
    expect(confirmLeave?.()).toBe(true);
    expect(dispatchBeforeUnload()).toBe(true);
  });

  it("clears confirmLeave after a successful save", async () => {
    mockHappyPath();
    saveCanvasVersionMock.mockResolvedValue(makeVersion(3, V2_CONTENT, "user_edit"));
    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    makeDirty();
    expect(useNavigationGuardStore.getState().confirmLeave).not.toBeNull();

    fireEvent.click(screen.getByTestId("canvas-save-button"));
    await waitFor(() => expect(saveCanvasVersionMock).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(useNavigationGuardStore.getState().confirmLeave).toBeNull());
  });

  it("blocks in-app anchor navigation while dirty via the capture handler", async () => {
    mockHappyPath();
    renderCanvasPage();
    await screen.findByLabelText("Canvas content editor");
    makeDirty();

    const anchor = document.createElement("a");
    anchor.setAttribute("href", "/chat/7");
    document.body.appendChild(anchor);
    // The capture handler only blocks when the user declines to leave;
    // setup.ts's global window.confirm mock returns true (leave allowed).
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    const click = new MouseEvent("click", { bubbles: true, cancelable: true });
    anchor.dispatchEvent(click);
    expect(click.defaultPrevented).toBe(true);

    // Accepting the confirm leaves navigation unprevented (guard stays wired).
    confirmSpy.mockReturnValue(true);
    const accepted = new MouseEvent("click", { bubbles: true, cancelable: true });
    anchor.dispatchEvent(accepted);
    expect(accepted.defaultPrevented).toBe(false);

    confirmSpy.mockRestore();
    anchor.remove();
  });
});
