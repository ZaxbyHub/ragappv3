import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { StuckStatesPanel } from "@/components/admin/StuckStatesPanel";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("@/lib/api/core", () => ({ default: { get } }));

it("shows totals and stable links to diagnostic records", async () => {
  get.mockResolvedValue({ data: {
    last_refreshed_at: "2026-12-13T16:00:00Z",
    vector_delete_count: 2, vector_deletes: [{ id: 12, file_id: 11 }],
    lease_job_count: 3, lease_jobs_by_queue: [{ queue: "ingestion", count: 3 }],
    draft_job_count: 1, draft_jobs: [{ id: 21, draft_id: 31 }],
  } });
  render(<MemoryRouter><StuckStatesPanel /></MemoryRouter>);
  await userEvent.setup().click(screen.getByRole("button", { name: "Check stuck jobs" }));
  expect(await screen.findByText("Vector deletes 2")).toBeVisible();
  expect(screen.getByText("ingestion 3")).toBeVisible();
  expect(screen.getByText("Capped draft jobs 1")).toBeVisible();
  expect(screen.getByRole("link", { name: "Vector cleanup record 12 for file 11" }))
    .toHaveAttribute("href", "?tab=maintenance&stuckRecord=vector-delete:12");
  expect(screen.getByRole("link", { name: "Draft job record 21 for draft 31" }))
    .toHaveAttribute("href", "?tab=maintenance&stuckRecord=draft-job:21");
  expect(screen.getByText(/do not have individual diagnostic links/)).toBeVisible();
});

it("resolves a diagnostic record from its reloadable settings URL", async () => {
  get.mockImplementation((path: string) => {
    if (path === "/admin/stuck-states/records/vector-delete/12") {
      return Promise.resolve({ data: {
        kind: "vector-delete", record_id: 12, attempts: 4, attempt_cap: 4,
        file_id: 11, vault_id: 7, draft_id: null, job_type: null,
      } });
    }
    return Promise.reject(new Error(`Unexpected request ${path}`));
  });
  render(
    <MemoryRouter initialEntries={["/settings?tab=maintenance&stuckRecord=vector-delete:12"]}>
      <StuckStatesPanel />
    </MemoryRouter>,
  );
  expect(await screen.findByRole("heading", { name: "Vector deletion cleanup record 12" })).toBeVisible();
  expect(screen.getByText("File identifier 11")).toBeVisible();
  expect(screen.getByText("Attempts 4 of 4")).toBeVisible();
});

it.each([
  [404, /no longer meets the stuck-state criteria/],
  [500, /could not load this diagnostic record/i],
] as const)("shows the diagnostic message for unsuccessful HTTP %s", async (status, message) => {
  get.mockRejectedValue({ response: { status } });
  render(
    <MemoryRouter initialEntries={["/settings?tab=maintenance&stuckRecord=draft-job:21"]}>
      <StuckStatesPanel />
    </MemoryRouter>,
  );
  expect(await screen.findByText(message)).toBeVisible();
});
