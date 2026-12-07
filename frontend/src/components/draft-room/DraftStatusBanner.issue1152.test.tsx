import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import { DraftStatusBanner } from "./DraftStatusBanner";
import type { DraftSummary } from "@/lib/api/draftRoom";

function makeDraft(status: DraftSummary["status"]): DraftSummary {
  return {
    id: 42,
    vault_id: 7,
    vault_access: "write",
    title: "Q3 press release",
    mode: "compose",
    status,
    tier: "standard",
    lock_version: 3,
    current_revision_id: 100,
    active_job_id: null,
    input_count: 1,
    open_blocker_count: 0,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ready_at: null,
  };
}

describe("DraftStatusBanner issue #1152 stage failure lifecycle", () => {
  it("shows a historical stage failure and clears it for a new running attempt", () => {
    const failureMessage =
      "Research failed. Review the stage in the newsroom before retrying.";
    const { rerender } = render(
      <DraftStatusBanner
        draft={makeDraft("failed")}
        factStatus={null}
        sourceOnly={false}
        retrievalPartial={false}
        evidenceInvalidated={false}
        vaultAccess="write"
        stageFailure={failureMessage}
      />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent(failureMessage);

    // A retry changes the same draft to running and no longer exposes the
    // previous attempt's stage failure.
    rerender(
      <DraftStatusBanner
        draft={makeDraft("running")}
        factStatus={null}
        sourceOnly={false}
        retrievalPartial={false}
        evidenceInvalidated={false}
        vaultAccess="write"
        stageFailure={undefined}
      />,
    );

    expect(screen.queryByText(failureMessage)).not.toBeInTheDocument();
  });
});
