import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { it, expect } from "vitest";
import { UploadActivityTimeline } from "@/components/layout/UploadActivityTimeline";

it("retains origin, attempt, and file identity when the later attempt uses a different name", async () => {
  const base = { started_at: "2026-12-13 16:00:00", status: "failed", lease_started_at: null, next_retry_at: null };
  render(<UploadActivityTimeline documentId="17" details={{
    original_filename: "Original.txt",
    attempts: [
      { ...base, attempt_number: 1, origin: "upload", original_filename: "Original.txt" },
      { ...base, attempt_number: 2, origin: "retry", original_filename: "Renamed.txt", status: "indexed" },
    ],
  }} />);
  await userEvent.setup().click(screen.getByText("Upload history"));
  expect(screen.getByText("File ID 17")).toBeVisible();
  expect(screen.getByText("Original file Original.txt")).toBeVisible();
  expect(screen.getByText(/Attempt 1 · Upload · Original.txt/)).toBeVisible();
  expect(screen.getByText(/Attempt 2 · Manual retry · Renamed.txt/)).toBeVisible();
});
