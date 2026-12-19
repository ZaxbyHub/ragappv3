import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { ActivityTray } from "@/components/layout/ActivityTray";
import type { ActivityJobRow } from "@/hooks/useJobStatus";

const { mockJobs } = vi.hoisted(() => ({ mockJobs: vi.fn() }));
vi.mock("@/hooks/useJobStatus", () => ({ useActivityJobs: mockJobs }));

it("shows ten terminal uploads in one group with a separate failure count", async () => {
  const rows: ActivityJobRow[] = Array.from({ length: 10 }, (_, index) => ({
    family: "ingest",
    key: `ingest-${index}`,
    title: `Guide ${index + 1}`,
    status: index === 9 ? "failed" : "indexed",
    phase: index === 9 ? "Failed" : "Indexed",
    terminal: true,
    cancellable: false,
    retryable: false,
    upload: {
      upload_group_key: "shared-upload",
      upload_group: { total_count: 10, unresolved_failure_count: 1, partial: false },
      attempt_number: 1,
    },
  }));
  mockJobs.mockReturnValue({ rows, loading: false, refresh: vi.fn() });

  render(<MemoryRouter><ActivityTray /></MemoryRouter>);
  const summary = screen.getByText("Completed upload · 10 files");
  expect(screen.getByText("1 unresolved failure")).toBeVisible();
  expect(summary).toHaveAccessibleName("Completed upload · 10 files, includes Guide 1");
  expect(summary.parentElement).not.toHaveAttribute("open");

  await userEvent.setup().click(summary);
  const outcomes = screen.getByRole("list", { name: "Upload outcomes" });
  expect(within(outcomes).getAllByRole("listitem")).toHaveLength(10);
  expect(within(outcomes).getByText("Guide 10 · Failed")).toBeVisible();
});
