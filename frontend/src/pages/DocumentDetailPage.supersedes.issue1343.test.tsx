// Issue #1343: the document page shows which same-vault document this one
// supersedes and lets a vault ADMIN set or clear it. The control is gated
// exactly on vault permission "admin" (fail closed) and fetches its candidate
// list only when opened. Mock structure mirrors DocumentDetailPage.issue1166.test.tsx.
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within, fireEvent } from "@testing-library/react";
import "@testing-library/jest-dom";
import { MemoryRouter, Routes, Route, useNavigate } from "react-router-dom";

const apiMock = vi.hoisted(() => ({
  getDocument: vi.fn(),
  getDocumentRawBlob: vi.fn(),
  setDocumentTags: vi.fn(),
  downloadDocument: vi.fn(),
  listTags: vi.fn(),
  listDocuments: vi.fn(),
  setDocumentSupersedes: vi.fn(),
}));

vi.mock("@/lib/api", () => apiMock);

vi.mock("sonner", () => {
  const toast = Object.assign(vi.fn(), {
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
    dismiss: vi.fn(),
  });
  return { toast };
});

vi.mock("@/hooks/useUploadMonitoring", () => ({
  useUploadMonitoring: () => {},
}));

const { vaultState } = vi.hoisted(() => ({
  vaultState: {
    vaults: [] as Array<{ id: number; name: string; current_user_permission?: string }>,
    activeVaultId: 1,
  },
}));
vi.mock("@/stores/useVaultStore", () => ({
  useVaultStore: vi.fn(
    (selector?: (state: typeof vaultState) => unknown) =>
      selector ? selector(vaultState) : vaultState
  ),
}));

import DocumentDetailPage from "@/pages/DocumentDetailPage";

const DOC = {
  id: "1",
  filename: "notice-2026.docx",
  vault_id: 1,
  size: 10,
  created_at: "2024-01-01",
  metadata: { status: "indexed", chunk_count: 1 },
  tags: [],
  supersedes_file_id: null as number | null,
};

const CANDIDATES = [
  { ...DOC },
  { ...DOC, id: "5", filename: "notice-2025.docx", supersedes_file_id: null },
  { ...DOC, id: "9", filename: "notice-2027.docx", supersedes_file_id: 1 },
];

function setPermission(permission: string | undefined) {
  vaultState.vaults = [{ id: 1, name: "Vault One", current_user_permission: permission }];
}

function renderDetail() {
  return render(
    <MemoryRouter initialEntries={["/documents/1"]}>
      <Routes>
        <Route path="/documents/:documentId" element={<DocumentDetailPage />} />
      </Routes>
    </MemoryRouter>
  );
}

function GoToDocumentTwo() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate("/documents/2")}>
      Go to document 2
    </button>
  );
}

async function openEditor() {
  fireEvent.click(await screen.findByRole("button", { name: "Change" }));
  return screen.findByLabelText("Document this one supersedes");
}

describe("DocumentDetailPage supersedes control (issue #1343)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setPermission("admin");
    apiMock.getDocument.mockResolvedValue(DOC);
    apiMock.listTags.mockResolvedValue([]);
    apiMock.listDocuments.mockResolvedValue({ documents: CANDIDATES, total: CANDIDATES.length });
  });

  it("shows the current state and offers the control to a vault admin", async () => {
    apiMock.getDocument.mockResolvedValue({ ...DOC, supersedes_file_id: 5 });
    renderDetail();

    const state = await screen.findByTestId("supersedes-state");
    expect(state).toHaveTextContent("This document supersedes Document #5.");
    expect(within(state).getByRole("link")).toHaveAttribute("href", "/documents/5");
    expect(screen.getByRole("button", { name: "Change" })).toHaveAttribute("aria-expanded", "false");
    // Lazy: nothing is listed until the control opens.
    expect(apiMock.listDocuments).not.toHaveBeenCalled();
  });

  it.each([["write"], ["read"], [undefined]])(
    "hides the control for permission %s (fail closed)",
    async (permission) => {
      setPermission(permission);
      renderDetail();

      expect(await screen.findByTestId("supersedes-state")).toHaveTextContent(
        "This document does not supersede another document."
      );
      expect(screen.queryByRole("button", { name: "Change" })).not.toBeInTheDocument();
    }
  );

  it("hides the control when the vault is absent from the store (fail closed)", async () => {
    vaultState.vaults = [];
    renderDetail();

    await screen.findByTestId("supersedes-state");
    expect(screen.queryByRole("button", { name: "Change" })).not.toBeInTheDocument();
  });

  it("lists same-vault candidates on open and saves the chosen document", async () => {
    apiMock.setDocumentSupersedes.mockResolvedValue({ ...DOC, supersedes_file_id: 5 });
    renderDetail();

    const select = await openEditor();
    expect(apiMock.listDocuments).toHaveBeenCalledTimes(1);
    expect(apiMock.listDocuments).toHaveBeenCalledWith(
      expect.objectContaining({ vaultId: 1, perPage: 1000 })
    );
    expect(screen.getByRole("button", { name: "Cancel" })).toHaveAttribute("aria-expanded", "true");
    // The document itself is not offered.
    const options = within(select).getAllByRole("option").map((o) => o.textContent);
    expect(options).toEqual(["None", "notice-2025.docx", "notice-2027.docx"]);
    // A candidate that supersedes this document is shown as its successor.
    expect(screen.getByTestId("superseded-by-state")).toHaveTextContent(
      "Superseded by notice-2027.docx."
    );

    fireEvent.change(select, { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Save supersession" }));

    await waitFor(() => {
      expect(screen.getByTestId("supersedes-state")).toHaveTextContent(
        "This document supersedes notice-2025.docx."
      );
    });
    expect(apiMock.setDocumentSupersedes).toHaveBeenCalledWith("1", 5);
    expect(screen.queryByLabelText("Document this one supersedes")).not.toBeInTheDocument();
  });

  it("clears the relation with null", async () => {
    apiMock.getDocument.mockResolvedValue({ ...DOC, supersedes_file_id: 5 });
    apiMock.setDocumentSupersedes.mockResolvedValue({ ...DOC, supersedes_file_id: null });
    renderDetail();

    await openEditor();
    fireEvent.click(screen.getByRole("button", { name: "Clear supersession" }));

    await waitFor(() => {
      expect(screen.getByTestId("supersedes-state")).toHaveTextContent(
        "This document does not supersede another document."
      );
    });
    expect(apiMock.setDocumentSupersedes).toHaveBeenCalledWith("1", null);
  });

  it("surfaces a rejected save and keeps the current state", async () => {
    apiMock.setDocumentSupersedes.mockRejectedValue(
      new Error("Setting this would create a supersession cycle")
    );
    renderDetail();

    const select = await openEditor();
    fireEvent.change(select, { target: { value: "9" } });
    fireEvent.click(screen.getByRole("button", { name: "Save supersession" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Setting this would create a supersession cycle"
    );
    expect(screen.getByTestId("supersedes-state")).toHaveTextContent(
      "This document does not supersede another document."
    );
    // The editor stays open so the admin can pick another document.
    expect(screen.getByLabelText("Document this one supersedes")).toBeInTheDocument();
  });

  it("drops a save that resolves after navigating to another document", async () => {
    const DOC2 = { ...DOC, id: "2", filename: "other.docx", supersedes_file_id: 7 };
    apiMock.getDocument.mockImplementation((id: string) =>
      Promise.resolve(String(id) === "2" ? DOC2 : DOC)
    );
    let resolveSave: (value: unknown) => void = () => {};
    apiMock.setDocumentSupersedes.mockReturnValue(
      new Promise((resolve) => {
        resolveSave = resolve;
      })
    );
    render(
      <MemoryRouter initialEntries={["/documents/1"]}>
        <GoToDocumentTwo />
        <Routes>
          <Route path="/documents/:documentId" element={<DocumentDetailPage />} />
        </Routes>
      </MemoryRouter>
    );

    const select = await openEditor();
    fireEvent.change(select, { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Save supersession" }));
    expect(apiMock.setDocumentSupersedes).toHaveBeenCalledWith("1", 5);

    // Navigate mid-save; document 2 loads with its own link.
    fireEvent.click(screen.getByRole("button", { name: "Go to document 2" }));
    await waitFor(() => {
      expect(screen.getByTestId("supersedes-state")).toHaveTextContent(
        "This document supersedes Document #7."
      );
    });

    // The save for document 1 resolves late: document 2 is unchanged.
    resolveSave({ ...DOC, supersedes_file_id: 5 });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByTestId("supersedes-state")).toHaveTextContent(
      "This document supersedes Document #7."
    );
    expect(screen.getByRole("heading", { name: /other\.docx/ })).toBeInTheDocument();
  });

  it("surfaces a failed candidate load", async () => {
    apiMock.listDocuments.mockRejectedValue(new Error("Network down"));
    renderDetail();

    fireEvent.click(await screen.findByRole("button", { name: "Change" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Network down");
    expect(screen.getByRole("button", { name: "Save supersession" })).toBeDisabled();
  });
});
