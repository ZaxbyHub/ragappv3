import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { it, expect } from "vitest";
import { UploadActivityTimeline } from "@/components/layout/UploadActivityTimeline";
import type { CompileActivityState } from "@/lib/api/activity";

const cases = [
  ["skipped", "Skipped", "Review compile settings"],
  ["failed", "Failed", "Check the compile job"],
  ["waiting", "Waiting", "Check Activity"],
  ["completed_without_article", "Completed without an article", "Check the source document"],
] satisfies [CompileActivityState, string, string][];

it.each(["wiki", "kms"] as const)("shows truthful %s compile outcomes", async (family) => {
  const user = userEvent.setup();
  for (const [state, outcome, action] of cases) {
    const view = render(<MemoryRouter><UploadActivityTimeline details={{ compile: { [family]: { state, url: "/unverified-article" } } }} /></MemoryRouter>);
    await user.click(screen.getByText("Upload history"));
    expect(screen.getByText(new RegExp(outcome))).toBeVisible();
    expect(screen.getByText(new RegExp(action))).toBeVisible();
    expect(screen.queryByText(/Article available/)).not.toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    view.unmount();
  }
});
