import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import CanvasPage from "./CanvasPage";
import type { CanvasArtifact, CanvasVersion } from "@/lib/api/canvas";

const { getCanvasArtifactMock, listCanvasVersionsMock, editCanvasRangeMock } = vi.hoisted(() => ({
  getCanvasArtifactMock: vi.fn(),
  listCanvasVersionsMock: vi.fn(),
  editCanvasRangeMock: vi.fn(),
}));

vi.mock("@/hooks/useCanvasCapabilities", () => ({
  useCanvasCapabilities: () => ({ data: { enabled: true }, isLoading: false, isError: false }),
}));

vi.mock("@/lib/api/canvas", async () => ({
  ...(await vi.importActual<typeof import("@/lib/api/canvas")>("@/lib/api/canvas")),
  getCanvasArtifact: getCanvasArtifactMock,
  listCanvasVersions: listCanvasVersionsMock,
  editCanvasRange: editCanvasRangeMock,
}));

const artifact: CanvasArtifact = {
  artifact_uid: "cav_crlf",
  session_id: 7,
  message_id: 42,
  turn_id: "turn-1",
  kind: "code",
  name: "demo.txt",
  language: "text",
  current_version_no: 1,
  source_refs: [],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

beforeEach(() => {
  getCanvasArtifactMock.mockReset();
  listCanvasVersionsMock.mockReset();
  editCanvasRangeMock.mockReset();
});

afterEach(cleanup);

it.each([
  {
    label: "a CRLF selection continuing into the next line",
    content: "first\r\nsecond\r\nthird",
    start: 0,
    end: 7,
    startLine: 1,
    endLine: 2,
  },
  {
    label: "a later line selected through its CRLF",
    content: "first\r\nsecond\r\nthird",
    start: 6,
    end: 13,
    startLine: 2,
    endLine: 2,
  },
  {
    label: "a lone CR within an LF-delimited server line",
    content: "first\rsecond\nthird",
    start: 6,
    end: 12,
    startLine: 1,
    endLine: 1,
  },
])("maps $label to the server line range (#1405 CRLF)", async ({
  content,
  start,
  end,
  startLine,
  endLine,
}) => {
  const version: CanvasVersion = {
    version_no: 1,
    name: null,
    origin: "created",
    model_edit: null,
    content_sha256: "sha-1",
    created_by: null,
    created_at: artifact.created_at,
    content,
  };
  const { content: _content, ...summary } = version;
  getCanvasArtifactMock.mockResolvedValue({ artifact, version });
  listCanvasVersionsMock.mockResolvedValue({ versions: [summary] });
  editCanvasRangeMock.mockResolvedValue({ ...version, version_no: 2, origin: "model_edit" });

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/chat/7/canvas/cav_crlf"]}>
        <Routes>
          <Route path="/chat/:sessionId/canvas/:artifactUid" element={<CanvasPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );

  const editor = (await screen.findByLabelText("Canvas content editor")) as HTMLTextAreaElement;
  expect(editor).toHaveValue("first\nsecond\nthird");
  editor.setSelectionRange(start, end);
  fireEvent.select(editor);
  fireEvent.click(screen.getByTestId("canvas-edit-selection-button"));
  fireEvent.change(await screen.findByLabelText("Model edit instruction"), {
    target: { value: "Update selected lines" },
  });
  fireEvent.click(screen.getByTestId("canvas-edit-range-apply"));

  await waitFor(() => expect(editCanvasRangeMock).toHaveBeenCalledWith(
    "cav_crlf",
    { start_line: startLine, end_line: endLine, instruction: "Update selected lines", base_version_no: 1 },
    expect.any(AbortSignal),
  ));
  await waitFor(() => expect(screen.queryByLabelText("Model edit instruction")).not.toBeInTheDocument());
});
