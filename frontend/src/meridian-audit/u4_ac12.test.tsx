import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { StuckStatesPanel } from "@/components/admin/StuckStatesPanel";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("@/lib/api/core", () => ({ default: { get } }));

it("shows totals and stable links to affected draft and document", async () => {
  get.mockResolvedValue({ data: {
    last_refreshed_at: "2026-12-13T16:00:00Z",
    vector_delete_count: 2, vector_deletes: [{ file_id: 11 }],
    lease_job_count: 3, lease_jobs_by_queue: [{ queue: "ingestion", count: 3 }],
    draft_job_count: 1, draft_jobs: [{ id: 21, draft_id: 31 }],
  } });
  render(<MemoryRouter><StuckStatesPanel /></MemoryRouter>);
  await userEvent.setup().click(screen.getByRole("button", { name: "Check stuck jobs" }));
  expect(await screen.findByText("Vector deletes 2")).toBeVisible();
  expect(screen.getByText("ingestion 3")).toBeVisible();
  expect(screen.getByText("Capped draft jobs 1")).toBeVisible();
  expect(screen.getByRole("link", { name: "Document 11" })).toHaveAttribute("href", "/documents/11");
  expect(screen.getByRole("link", { name: "Draft 31" })).toHaveAttribute("href", "/draft-room/31");
});
