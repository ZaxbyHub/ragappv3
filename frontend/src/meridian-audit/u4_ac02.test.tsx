import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { it, expect } from "vitest";
import { UploadActivityTimeline } from "@/components/layout/UploadActivityTimeline";
import type { CompileActivityState } from "@/lib/api/activity";

it.each([
  ["skipped", "Skipped", "Review compile settings"],
  ["failed", "Failed", "Check the compile job"],
  ["waiting", "Waiting", "Check Activity"],
  ["completed_without_article", "Completed without an article", "Check the source document"],
] satisfies [CompileActivityState, string, string][])("shows a next step for %s without an article link", async (state, outcome, action) => {
  render(<MemoryRouter><UploadActivityTimeline details={{ compile: { wiki: { state, url: "/wiki?page=4" } } }} /></MemoryRouter>);
  await userEvent.setup().click(screen.getByText("Upload history"));
  expect(screen.getByText(new RegExp(outcome))).toBeVisible();
  expect(screen.getByText(new RegExp(action))).toBeVisible();
  expect(screen.queryByRole("link")).not.toBeInTheDocument();
});
