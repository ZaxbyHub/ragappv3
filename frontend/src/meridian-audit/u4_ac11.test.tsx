import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { StuckStatesPanel } from "@/components/admin/StuckStatesPanel";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("@/lib/api/core", () => ({ default: { get } }));

it("shows an explicit zero state from a verified operator response", async () => {
  get.mockResolvedValue({ data: {
    last_refreshed_at: "2026-12-13T16:00:00Z",
    vector_delete_count: 0, vector_deletes: [],
    lease_job_count: 0, lease_jobs_by_queue: [],
    draft_job_count: 0, draft_jobs: [],
  } });
  render(<MemoryRouter><StuckStatesPanel /></MemoryRouter>);
  await userEvent.setup().click(screen.getByRole("button", { name: "Check stuck jobs" }));
  expect(await screen.findByText("Nothing needs attention.")).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent("Stuck jobs checked. 0 need attention.");
  expect(get).toHaveBeenCalledWith("/admin/stuck-states", expect.objectContaining({ signal: expect.any(AbortSignal) }));
});
