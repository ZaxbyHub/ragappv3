import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { it, expect } from "vitest";
import { UploadActivityTimeline } from "@/components/layout/UploadActivityTimeline";
import type { UploadActivity } from "@/lib/api/activity";

it("shows lease and retry timing, then outcomes with the original attempt on reload", async () => {
  const now = new Date();
  const detail = (status: string): UploadActivity => ({
    lease_started_at: now.toISOString(),
    next_retry_at: new Date(now.valueOf() + 60_000).toISOString(),
    attempts: [{
      attempt_number: 1,
      origin: "upload",
      original_filename: "Policy.txt",
      started_at: now.toISOString(),
      status,
      lease_started_at: null,
      next_retry_at: null,
    }],
  });
  const user = userEvent.setup();
  const first = render(<><UploadActivityTimeline details={detail("processing")} /><UploadActivityTimeline details={detail("processing")} /></>);
  for (const toggle of screen.getAllByText("Upload history")) await user.click(toggle);
  expect(screen.getAllByText(/Lease age/)).toHaveLength(2);
  expect(screen.getAllByText(/Next retry/)).toHaveLength(2);
  first.unmount();

  const reclaimed = render(<UploadActivityTimeline details={{
    attempts: detail("pending").attempts,
    retry_ready_now: true,
  }} />);
  await user.click(screen.getByText("Upload history"));
  expect(screen.getByText("Ready to retry")).toBeVisible();
  expect(screen.queryByText(/Next retry/)).not.toBeInTheDocument();
  reclaimed.unmount();

  render(<><UploadActivityTimeline details={detail("indexed")} /><UploadActivityTimeline details={detail("failed")} /></>);
  for (const toggle of screen.getAllByText("Upload history")) await user.click(toggle);
  expect(screen.getAllByText(/Attempt 1 · Upload/)).toHaveLength(2);
  expect(screen.getByText(/Upload · Policy.txt · indexed/)).toBeVisible();
  expect(screen.getByText(/Upload · Policy.txt · failed/)).toBeVisible();
});
