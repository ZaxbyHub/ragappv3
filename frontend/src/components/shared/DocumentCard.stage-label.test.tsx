// src/components/shared/DocumentCard.stage-label.test.tsx
// PR #1300 review F-010 (L1-01): the mobile DocumentCard built its own stage
// label — a raw backend phase ("extracting_text") and "Waiting" for a
// terminal "partial" document. Issue #1166 AC1 requires ONE stage
// vocabulary on every surface, so the card must derive its label from the
// shared `stageLabel` the documents table row uses.

import { render, screen } from "@testing-library/react";
import "@testing-library/jest-dom";
import { describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { DocumentCard } from "@/components/shared/DocumentCard";

function renderCard(metadata: Record<string, unknown>) {
  return render(
    <MemoryRouter>
      <DocumentCard
        document={{ id: "doc-1", filename: "report.pdf", metadata }}
        onDelete={vi.fn()}
      />
    </MemoryRouter>,
  );
}

describe("DocumentCard stage label (shared #1166 vocabulary)", () => {
  it("humanizes a raw backend phase", () => {
    renderCard({ status: "processing", phase: "extracting_text" });
    expect(screen.getByText("Extracting text")).toBeInTheDocument();
    expect(screen.queryByText("extracting_text")).not.toBeInTheDocument();
  });

  it("renders a partial document as completed-with-failures, never 'Waiting'", () => {
    renderCard({ status: "partial", chunks_failed: 3, progress_percent: 100 });
    expect(screen.getByText("3 chunks failed to embed")).toBeInTheDocument();
    expect(screen.queryByText("Waiting")).not.toBeInTheDocument();
  });

  it("renders a partial document without failure detail as 'Completed with failures'", () => {
    renderCard({ status: "partial" });
    expect(screen.getByText("Completed with failures")).toBeInTheDocument();
    expect(screen.queryByText("Waiting")).not.toBeInTheDocument();
  });
});
