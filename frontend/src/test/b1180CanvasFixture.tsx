import { createHash } from "node:crypto";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { expect, vi } from "vitest";

import CanvasPage from "@/components/canvas/CanvasPage";
import type { CanvasArtifact, CanvasVersion } from "@/lib/api/canvas";

const api = vi.hoisted(() => ({
  getCanvasArtifact: vi.fn(),
  listCanvasVersions: vi.fn(),
  getCanvasVersion: vi.fn(),
  editCanvasRange: vi.fn(),
  downloadCanvasVersion: vi.fn(),
  restoreCanvasVersion: vi.fn(),
}));

vi.mock("@/hooks/useCanvasCapabilities", () => ({
  useCanvasCapabilities: () => ({ data: { enabled: true }, isLoading: false, isError: false }),
}));

vi.mock("@/lib/api/canvas", async () => ({
  ...(await vi.importActual<typeof import("@/lib/api/canvas")>("@/lib/api/canvas")),
  ...api,
}));

const artifact: CanvasArtifact = {
  artifact_uid: "cav_b1180",
  session_id: 7,
  message_id: 42,
  turn_id: "turn-1",
  kind: "code",
  name: "selection.txt",
  language: "text",
  current_version_no: 2,
  source_refs: [],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const instruction = "Replace selected lines";

export function bytes(content: string) {
  return Array.from(new TextEncoder().encode(content));
}

export function digest(content: string) {
  return createHash("sha256").update(content, "utf8").digest("hex");
}

function makeVersion(version_no: number, content: string, origin: CanvasVersion["origin"]): CanvasVersion {
  return {
    version_no,
    content,
    origin,
    name: null,
    model_edit: null,
    content_sha256: digest(content),
    created_at: artifact.created_at,
  };
}

export function mountCanvas() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/chat/7/canvas/cav_b1180"]}>
        <Routes>
          <Route path="/chat/:sessionId/canvas/:artifactUid" element={<CanvasPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

export function seedCanvas(content: string, earlierContent = "earlier revision\n") {
  Object.values(api).forEach((mock) => mock.mockReset());

  // Keep the server fixture across component mounts, while each mount has a fresh query client.
  const versions = [makeVersion(1, earlierContent, "created"), makeVersion(2, content, "user_edit")];
  const current = () => versions[versions.length - 1];
  const savedVersion = (versionNo: number) =>
    versions.find((version) => version.version_no === versionNo)!;

  api.getCanvasArtifact.mockImplementation(async () => ({
    artifact: { ...artifact, current_version_no: current().version_no },
    version: { ...current() },
  }));
  api.listCanvasVersions.mockImplementation(async () => ({
    versions: versions.map(({ content: _content, ...summary }) => summary),
  }));
  api.getCanvasVersion.mockImplementation(async (_uid: string, versionNo: number) => ({
    ...savedVersion(versionNo),
  }));
  api.editCanvasRange.mockImplementation(async (_uid, { start_line, end_line }) => {
    const lines = current().content.split("\n");
    lines.splice(start_line - 1, end_line - start_line + 1, "replacement");
    const edited = makeVersion(current().version_no + 1, lines.join("\n"), "model_edit");
    versions.push(edited);
    return { ...edited };
  });
  api.downloadCanvasVersion.mockImplementation(async (_uid: string, versionNo: number) => ({
    blob: new Blob([savedVersion(versionNo).content]),
    filename: "selection.txt",
  }));
  api.restoreCanvasVersion.mockImplementation(async (_uid, { version_no }) => {
    const restored = makeVersion(current().version_no + 1, savedVersion(version_no).content, "restore");
    versions.push(restored);
    return { ...restored };
  });

  return api;
}

export async function setSelection(start: number, end: number) {
  const editor = await screen.findByLabelText<HTMLTextAreaElement>("Canvas content editor");
  editor.setSelectionRange(start, end);
  fireEvent.select(editor);
  return editor;
}

export async function submitSelection(start: number, end: number, startLine: number, endLine: number) {
  await setSelection(start, end);
  fireEvent.click(screen.getByTestId("canvas-edit-selection-button"));
  fireEvent.change(await screen.findByLabelText("Model edit instruction"), { target: { value: instruction } });
  fireEvent.click(screen.getByTestId("canvas-edit-range-apply"));
  await waitFor(() => expect(screen.queryByLabelText("Model edit instruction")).not.toBeInTheDocument());
  expect(api.editCanvasRange).toHaveBeenCalledExactlyOnceWith(
    artifact.artifact_uid,
    { start_line: startLine, end_line: endLine, instruction, base_version_no: 2 },
    expect.any(AbortSignal),
  );
}

export async function expectOpenedVersion(content: string, sentinelLine: number, sentinel: string) {
  const editor = await screen.findByLabelText<HTMLTextAreaElement>("Canvas content editor");
  expect(bytes(editor.value.split("\n")[sentinelLine - 1])).toEqual(bytes(sentinel));
  expect(editor).toHaveValue(content);
}

export async function expectPriorVersion(versionNo: number, content: string) {
  const button = await waitFor(() => {
    const match = screen.getAllByTestId("canvas-version-button")
      .find((candidate) => candidate.getAttribute("data-version-no") === String(versionNo));
    if (!match) throw new Error("Missing Canvas version " + versionNo);
    return match;
  });
  const previousCalls = api.getCanvasVersion.mock.calls.length;
  fireEvent.click(button);
  await waitFor(() => expect(api.getCanvasVersion).toHaveBeenCalledTimes(previousCalls + 1));
  expect(api.getCanvasVersion).toHaveBeenLastCalledWith(artifact.artifact_uid, versionNo);
  await waitFor(() => expect(screen.getByLabelText("Canvas content editor")).toHaveValue(content));
  const historical = await api.getCanvasVersion.mock.results[previousCalls].value;
  expect(historical).toMatchObject({ version_no: versionNo, content, content_sha256: digest(content) });
}
