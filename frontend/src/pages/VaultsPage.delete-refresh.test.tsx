/**
 * PR #1300 review L4-08: the delete dialog's memory-fate counts came from the
 * vault-list snapshot taken at page mount. Memories created or deleted since
 * then made the prediction wrong. Opening the dialog now refetches the vault
 * (GET /vaults/{id}) and shows its current counts.
 *
 * Harness mirrors src/tests/memory_scope_and_vault_deletion_lifecycle.test.tsx:
 * the real VaultsPage, store and Radix dialog; only the shared axios
 * instance's HTTP methods are faked.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom";

vi.mock("sonner", () => ({
  toast: {
    success: vi.fn(),
    error: vi.fn(),
  },
}));

import apiClient from "@/lib/api";
import type { Vault } from "@/lib/api";
import { useVaultStore } from "@/stores/useVaultStore";
import VaultsPage from "@/pages/VaultsPage";

function makeVault(overrides: Partial<Vault> & Pick<Vault, "id" | "name">): Vault {
  return {
    description: "",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    file_count: 0,
    indexed_file_count: 0,
    memory_count: 0,
    vault_memory_count: 0,
    personal_memory_count: 0,
    session_count: 0,
    org_id: null,
    current_user_permission: "admin",
    effective_enrichment_enabled: false,
    effective_multimodal_enabled: false,
    ...overrides,
  };
}

// Mount-time list snapshot: 1 vault memory, 0 personal.
const LISTED = makeVault({ id: 2, name: "Beta Research", memory_count: 1, vault_memory_count: 1, personal_memory_count: 0 });
// The server's current state when the dialog opens.
const CURRENT = { ...LISTED, memory_count: 7, vault_memory_count: 4, personal_memory_count: 3 };

let getSpy: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  useVaultStore.setState({ vaults: [], loading: false, error: null, activeVaultId: 2 });
  getSpy = vi.spyOn(apiClient, "get").mockImplementation((async (url: string) => {
    if (url === "/vaults/accessible") return { data: { vaults: [LISTED], total: 1 } };
    if (url === "/organizations/") return { data: [] };
    if (url === "/vaults/2") return { data: CURRENT };
    throw new Error(`unexpected GET ${url}`);
  }) as typeof apiClient.get);
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});

afterEach(() => {
  vi.restoreAllMocks();
});

function deleteButtonFor(vaultName: string): HTMLElement {
  let card = screen.getByRole("heading", { name: vaultName }).parentElement;
  while (card && !within(card).queryByTitle("Delete vault")) card = card.parentElement;
  if (!card) throw new Error(`no card for ${vaultName}`);
  return within(card).getByTitle("Delete vault");
}

describe("VaultsPage delete dialog memory-fate counts (review L4-08)", () => {
  it("refetches the vault on open and shows its current counts, not the mount snapshot", async () => {
    render(<VaultsPage />);
    await screen.findByRole("heading", { name: "Beta Research" });

    fireEvent.click(deleteButtonFor("Beta Research"));
    const dialog = await screen.findByRole("dialog", { name: "Delete Vault" });

    await waitFor(() => expect(getSpy.mock.calls.map((call) => String(call[0]))).toContain("/vaults/2"));
    await waitFor(() =>
      expect(within(dialog).getByTestId("delete-vault-memory-fate-vault")).toHaveTextContent(
        "4 vault memories will be permanently deleted with this vault.",
      ),
    );
    expect(within(dialog).getByTestId("delete-vault-memory-fate-personal")).toHaveTextContent(
      "3 personal memories will be kept for their authors and detached from this vault.",
    );
  });

  it("keeps the list counts when the refetch fails", async () => {
    getSpy.mockImplementation((async (url: string) => {
      if (url === "/vaults/accessible") return { data: { vaults: [LISTED], total: 1 } };
      if (url === "/organizations/") return { data: [] };
      throw new Error("vault refresh unavailable");
    }) as typeof apiClient.get);
    render(<VaultsPage />);
    await screen.findByRole("heading", { name: "Beta Research" });

    fireEvent.click(deleteButtonFor("Beta Research"));
    const dialog = await screen.findByRole("dialog", { name: "Delete Vault" });
    await waitFor(() => expect(console.error).toHaveBeenCalled());
    expect(within(dialog).getByTestId("delete-vault-memory-fate-vault")).toHaveTextContent(
      "1 vault memory will be permanently deleted with this vault.",
    );
  });
});
