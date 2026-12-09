// frontend/src/pages/deleteConfirm.issue1160.test.tsx
//
// Issue #1160 AC3 (DISCRIMINATING): the delete handlers of the wiki list
// (bulk delete), the wiki page detail and the KMS entry detail must not call
// the browser's native confirm. They use the repo's in-app confirmation
// dialog (components/documents/ConfirmDialog, already used by
// DocumentsPage and CanvasPage): Cancel keeps the item, Delete removes it.
//
// At base each handler calls window.confirm (test/setup.ts stubs it to
// return true), so no dialog ever opens and the delete fires immediately.
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within, act } from "@testing-library/react";
import "@testing-library/jest-dom";
import { MemoryRouter, Routes, Route } from "react-router-dom";

const removePageMock = vi.hoisted(() => vi.fn());
const wikiSelectedPage = vi.hoisted(() => ({
  id: 9,
  vault_id: 42,
  slug: "release-process",
  title: "Release process",
  page_type: "procedure",
  markdown: "",
  summary: "",
  status: "draft",
  confidence: 1,
  created_by: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  last_compiled_at: null,
  claims: [],
  entities: [],
  lint_findings: [],
}));

vi.mock("@/lib/api", () => ({
  bulkWikiPageAction: vi.fn().mockResolvedValue({}),
  getWikiActivityFeed: vi.fn().mockResolvedValue([]),
  getKMSEntry: vi.fn(),
  updateKMSEntry: vi.fn(),
  deleteKMSEntry: vi.fn().mockResolvedValue(undefined),
  downloadDocument: vi.fn(),
}));

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

vi.mock("@/stores/useVaultStore", () => ({
  useVaultStore: () => ({ activeVaultId: 42 }),
}));

vi.mock("@/components/vault/VaultSelector", () => ({
  VaultSelector: () => <div data-testid="vault-selector" />,
}));

vi.mock("@/hooks/useWikiEventStream", () => ({
  useWikiEventStream: () => undefined,
}));

vi.mock("@/hooks/useWikiData", () => ({
  useWikiData: () => ({
    pages: [],
    total: 0,
    selectedPage: wikiSelectedPage,
    lintFindings: [],
    loading: false,
    loadingMore: false,
    error: null,
    fetchPages: vi.fn(),
    loadMore: vi.fn(),
    openPage: vi.fn(),
    closePage: vi.fn(),
    createPage: vi.fn(),
    editPage: vi.fn(),
    removePage: removePageMock,
    fetchLintFindings: vi.fn(),
    runLint: vi.fn().mockResolvedValue([]),
  }),
}));

// The detail pane is a separate surface; a stub exposes its Delete control.
vi.mock("./WikiPageDetail", () => ({
  WikiPageDetail: ({ onDelete }: { onDelete: () => void }) => (
    <button type="button" onClick={onDelete}>
      Delete page
    </button>
  ),
}));
vi.mock("./WikiEditDialog", () => ({ WikiEditDialog: () => null }));
vi.mock("./WikiLintPanel", () => ({ WikiLintPanel: () => null }));
vi.mock("./WikiJobsPanel", () => ({ WikiJobsPanel: () => null }));

import { WikiPageList } from "./WikiPageList";
import WikiPage from "./WikiPage";
import KMSDetailPage from "./KMSDetailPage";
import { bulkWikiPageAction, deleteKMSEntry, getKMSEntry, type WikiPage as WikiPageType } from "@/lib/api";

const confirmSpy = window.confirm as unknown as ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.clearAllMocks();
  removePageMock.mockResolvedValue(undefined);
});

/** The in-app dialog: Cancel, then reopen and Delete. */
async function cancelThenConfirm(open: () => void, deleteCalled: () => number) {
  await act(async () => open());
  let dialog = await screen.findByRole("dialog");
  expect(confirmSpy).not.toHaveBeenCalled();
  expect(deleteCalled()).toBe(0);

  await act(async () => {
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(deleteCalled()).toBe(0);

  await act(async () => open());
  dialog = await screen.findByRole("dialog");
  await act(async () => {
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
  });
  await waitFor(() => expect(deleteCalled()).toBe(1));
  expect(confirmSpy).not.toHaveBeenCalled();
}

describe("Issue #1160 AC3 — wiki and KMS deletes use the in-app confirmation dialog", () => {
  it("WikiPageList bulk delete", async () => {
    const page = { ...wikiSelectedPage, id: 1, title: "Page One" } as unknown as WikiPageType;
    render(
      <MemoryRouter>
        <WikiPageList pages={[page]} loading={false} onSelect={vi.fn()} vaultId={7} />
      </MemoryRouter>
    );
    fireEvent.click(screen.getByLabelText("Select Page One"));
    await cancelThenConfirm(
      () => fireEvent.click(screen.getByRole("button", { name: /^delete$/i })),
      () => vi.mocked(bulkWikiPageAction).mock.calls.length
    );
    expect(bulkWikiPageAction).toHaveBeenCalledWith(7, [1], "delete");
  });

  it("WikiPage detail delete", async () => {
    render(
      <MemoryRouter>
        <WikiPage />
      </MemoryRouter>
    );
    await cancelThenConfirm(
      () => fireEvent.click(screen.getByRole("button", { name: "Delete page" })),
      () => removePageMock.mock.calls.length
    );
    expect(removePageMock).toHaveBeenCalledWith(9);
  });

  it("KMSDetailPage delete", async () => {
    vi.mocked(getKMSEntry).mockResolvedValue({
      id: 5,
      vault_id: 42,
      file_id: null,
      slug: "entry-5",
      title: "Rotate keys",
      body: "",
      summary: "",
      tags_json: "[]",
      tags: [],
      source_type: "manual",
      status: "draft",
      created_by: null,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
      last_compiled_at: null,
    } as unknown as Awaited<ReturnType<typeof getKMSEntry>>);
    render(
      <MemoryRouter initialEntries={["/kms/5"]}>
        <Routes>
          <Route path="/kms/:entryId" element={<KMSDetailPage />} />
          <Route path="/kms" element={<div>KMS list</div>} />
        </Routes>
      </MemoryRouter>
    );
    const deleteButton = await screen.findByRole("button", { name: /delete/i });
    await cancelThenConfirm(
      () => fireEvent.click(deleteButton),
      () => vi.mocked(deleteKMSEntry).mock.calls.length
    );
    expect(deleteKMSEntry).toHaveBeenCalledWith(5);
  });
});
