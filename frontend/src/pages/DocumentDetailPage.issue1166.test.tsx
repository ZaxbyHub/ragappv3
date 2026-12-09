// frontend/src/pages/DocumentDetailPage.issue1166.test.tsx
//
// Issue #1166 maintainer extra X3: the document detail page shows the
// document's vault name and its uploader, as the detail response reports them
// (backend documents.py get_document: vault_name + uploaded_by). A document
// with no recorded uploader says so instead of guessing.
//
// Mock structure mirrors DocumentDetailPage.k01.test.tsx.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import "@testing-library/jest-dom";
import { MemoryRouter, Routes, Route } from "react-router-dom";

const apiMock = vi.hoisted(() => ({
  getDocument: vi.fn(),
  getDocumentRawBlob: vi.fn(),
  setDocumentTags: vi.fn(),
  downloadDocument: vi.fn(),
  listTags: vi.fn(),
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
    vaults: [{ id: 1, name: "Vault One", current_user_permission: "read" }],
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

const BASE = {
  id: "1",
  filename: "contract.pdf",
  vault_id: 1,
  size: 10,
  created_at: "2024-01-01",
  metadata: { status: "indexed", chunk_count: 1 },
  tags: [],
};

function renderDetail() {
  return render(
    <MemoryRouter initialEntries={["/documents/1"]}>
      <Routes>
        <Route path="/documents/:documentId" element={<DocumentDetailPage />} />
      </Routes>
    </MemoryRouter>
  );
}

/** The value shown under a Details label. */
async function detailValue(label: string): Promise<string> {
  const term = await screen.findByText(label, { selector: "p" });
  return term.nextElementSibling?.textContent ?? "";
}

describe("DocumentDetailPage shows the vault and the uploader (#1166 X3)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.getDocumentRawBlob.mockResolvedValue({ text: async () => "" });
    apiMock.listTags.mockResolvedValue([]);
  });

  it("renders the vault name and the uploader's name from the detail response", async () => {
    apiMock.getDocument.mockResolvedValue({
      ...BASE,
      vault_name: "Contracts",
      uploaded_by: { username: "uma", full_name: "Uma Uploader" },
    });
    renderDetail();
    expect(await detailValue("Vault")).toBe("Contracts");
    expect(await detailValue("Uploaded by")).toBe("Uma Uploader (uma)");
  });

  it("falls back to the username when the uploader has no full name", async () => {
    apiMock.getDocument.mockResolvedValue({
      ...BASE,
      vault_name: "Contracts",
      uploaded_by: { username: "uma", full_name: "" },
    });
    renderDetail();
    expect(await detailValue("Uploaded by")).toBe("uma");
  });

  it("says the uploader is not recorded rather than inventing one", async () => {
    apiMock.getDocument.mockResolvedValue({ ...BASE, vault_name: "Contracts", uploaded_by: null });
    renderDetail();
    expect(await detailValue("Uploaded by")).toBe("Not recorded");
    // The vault still shows.
    expect(await detailValue("Vault")).toBe("Contracts");
  });

  it("uses the vault store's name when the response carries none", async () => {
    apiMock.getDocument.mockResolvedValue({ ...BASE });
    renderDetail();
    const value = await detailValue("Vault");
    expect(value).toBe("Vault One");
    expect(within(document.body).queryByText(/undefined|null/)).toBeNull();
  });
});
