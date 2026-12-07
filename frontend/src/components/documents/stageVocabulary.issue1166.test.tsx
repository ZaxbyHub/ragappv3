// frontend/src/components/documents/stageVocabulary.issue1166.test.tsx
//
// Issue #1166 AC1 (DISCRIMINATING): while a file is being ingested, the
// upload queue row and the documents table row must show its stage with the
// SAME label. Both rows are fed the same server status snapshot (the queue
// through the upload store's fields, the table through the list row), and
// the label each surface actually renders is compared.
//
// At base the queue renders the store's humanized `phaseLabel` ("Embedding")
// or its own status words ("Processing", "Error") while the table renders
// the documentProgress vocabulary (phase_message ?? phase ?? "Waiting" /
// "Failed"), so every case below disagrees.
import { describe, expect, it, vi } from "vitest";
import { render, within } from "@testing-library/react";
import "@testing-library/jest-dom";
import { MemoryRouter } from "react-router-dom";
import { UploadQueue } from "./UploadQueue";
import { DocumentTable } from "./DocumentTable";
import { phaseLabelFor, type UploadFile } from "@/stores/useUploadStore";
import type { Document } from "@/lib/api";

interface Snapshot {
  status: "processing" | "error" | "indexed";
  phase: string | null;
  phase_message: string | null;
}

const FILE_NAME = "quarterly-report.pdf";

function uploadFrom(snapshot: Snapshot): UploadFile {
  // Mirrors useUploadStore.snapshotToPatch for these fields.
  return {
    id: "u1",
    file: new File(["x"], FILE_NAME, { type: "application/pdf" }),
    uploadProgress: 100,
    progress: 100,
    status: snapshot.status,
    documentId: "42",
    phase: snapshot.phase,
    phaseLabel: phaseLabelFor(snapshot.phase),
    phaseMessage: snapshot.phase_message,
    error: snapshot.status === "error" ? "Parser could not read the file" : undefined,
  };
}

function documentFrom(snapshot: Snapshot): Document {
  return {
    id: "42",
    filename: FILE_NAME,
    size: 1024,
    created_at: "2026-01-01",
    phase: snapshot.phase,
    phase_message: snapshot.phase_message,
    metadata: { status: snapshot.status, chunk_count: 0 },
  } as unknown as Document;
}

/** The stage label the queue row renders next to the file name. */
function queueStageLabel(snapshot: Snapshot): string {
  const view = render(
    <UploadQueue
      uploads={[uploadFrom(snapshot)]}
      onClearCompleted={vi.fn()}
      onCancel={vi.fn()}
      onRetry={vi.fn()}
      onRemove={vi.fn()}
    />
  );
  const name = view.getByTitle(FILE_NAME);
  // Row header: <span title=name/> then the controls group whose first span
  // is the stage label.
  const label = name.nextElementSibling?.querySelector("span");
  const text = label?.textContent ?? "";
  view.unmount();
  return text;
}

/** The stage label the table row renders in its Progress cell. */
function tableStageLabel(snapshot: Snapshot): string {
  const view = render(
    <MemoryRouter>
      <DocumentTable
        documents={[documentFrom(snapshot)]}
        selectedIds={new Set()}
        canOrganizeDocuments
        canMutateDocuments
        filenameColWidth={240}
        onResizeMouseDown={vi.fn()}
        onResizeKeyDown={vi.fn()}
        onResizeTouchStart={vi.fn()}
        onSelectAll={vi.fn()}
        onSelectOne={vi.fn()}
        wikiStatusMap={{}}
        compilingDocIds={new Set()}
        onCompileDocument={vi.fn()}
        onDownload={vi.fn()}
        onDelete={vi.fn()}
        sortBy="created_at"
        sortOrder="desc"
        onSort={vi.fn()}
      />
    </MemoryRouter>
  );
  const row = view.getByRole("link", { name: FILE_NAME }).closest("tr") as HTMLElement;
  // Columns: select, filename, status, PROGRESS, ...
  const progressCell = within(row).getAllByRole("cell")[3];
  const text = progressCell.querySelector("span")?.textContent ?? "";
  view.unmount();
  return text;
}

describe("Issue #1166 AC1 — one stage vocabulary for the queue and the table", () => {
  const cases: Array<[string, Snapshot]> = [
    // The backend sets phase + message together (document_processor.py).
    ["phase with server message", { status: "processing", phase: "embedding", phase_message: "Embedding 12 chunks" }],
    ["phase without a message", { status: "processing", phase: "chunking", phase_message: null }],
    ["accepted, no phase reported yet", { status: "processing", phase: null, phase_message: null }],
    ["failed with a server reason", { status: "error", phase: "error", phase_message: "Parsing failed" }],
  ];

  it.each(cases)("%s: the queue and the table show the same stage label", (_name, snapshot) => {
    const table = tableStageLabel(snapshot);
    const queue = queueStageLabel(snapshot);
    expect(table).not.toBe("");
    expect(queue).toBe(table);
  });
});
