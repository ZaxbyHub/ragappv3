/**
 * Vault UI lifecycle checks for #1168 AC6 (= #800 AC8) and #1160 AC4/AC5.
 *
 * Renders the real VaultsPage with the real vault store, the real Radix
 * dialogs and the real VaultMembersPanel / VaultGroupAccessPanel. Only the
 * HTTP boundary is faked: the shared axios instance's get/post/delete are
 * spied, so every assertion is about the request the UI actually issues.
 *
 * - AC6: a vault admin opens a vault's access surface, finds both panels,
 *   performs a member and a group operation, and each request targets the
 *   intended vault id; read/write members never get the controls.
 * - #1160 AC4: the delete confirm control stays disabled until the vault's
 *   exact name is typed.
 * - #1160 AC5: before confirmation the dialog predicts the approved memory
 *   fate (vault memories deleted, personal memories kept and detached,
 *   global/other-vault memories untouched) with the vault's exact counts,
 *   and delayed / rejected / completed deletes report only what the server
 *   confirmed.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom";

vi.mock("sonner", () => ({
  toast: {
    success: vi.fn(),
    error: vi.fn(),
  },
}));

import { toast } from "sonner";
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

const VAULTS: Vault[] = [
  makeVault({ id: 1, name: "Alpha", memory_count: 5, vault_memory_count: 3, personal_memory_count: 2 }),
  makeVault({ id: 2, name: "Beta Research", memory_count: 1, vault_memory_count: 1, personal_memory_count: 0 }),
  makeVault({ id: 3, name: "Gamma", current_user_permission: "write", vault_memory_count: 4, personal_memory_count: 1 }),
  makeVault({ id: 4, name: "Delta", current_user_permission: "read" }),
  makeVault({ id: 5, name: "Empty", vault_memory_count: 0, personal_memory_count: 0 }),
];

type Deferred = { promise: Promise<unknown>; resolve: (v: unknown) => void; reject: (e: unknown) => void };
function deferred(): Deferred {
  let resolve!: (v: unknown) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<unknown>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

let deleteImpl: (url: string) => Promise<unknown>;

function installHttpFakes() {
  const get = vi.spyOn(apiClient, "get").mockImplementation((async (url: string) => {
    if (url === "/vaults/accessible") return { data: { vaults: VAULTS, total: VAULTS.length } };
    if (url === "/organizations/") return { data: [] };
    const members = url.match(/^\/vaults\/(\d+)\/members$/);
    if (members) {
      return {
        data: {
          members: [
            { user_id: 11, username: "owner", full_name: "Vault Owner", permission: "admin", granted_at: "2026-01-02" },
          ],
          total: 1,
        },
      };
    }
    const groups = url.match(/^\/vaults\/(\d+)\/group-access$/);
    if (groups) {
      return {
        data: {
          group_access: [
            { group_id: 21, group_name: "Analysts", org_name: "Acme", permission: "read", granted_at: "2026-01-03", granted_by: "owner" },
          ],
          total: 1,
        },
      };
    }
    throw new Error(`unexpected GET ${url}`);
  }) as typeof apiClient.get);
  const post = vi.spyOn(apiClient, "post").mockImplementation((async () => ({ data: {} })) as typeof apiClient.post);
  const del = vi
    .spyOn(apiClient, "delete")
    .mockImplementation(((url: string) => deleteImpl(url)) as typeof apiClient.delete);
  return { get, post, del };
}

let http: ReturnType<typeof installHttpFakes>;

async function renderPage() {
  render(<VaultsPage />);
  await screen.findByRole("heading", { name: "Beta Research" });
}

function getUrls(spy: { mock: { calls: unknown[][] } }): string[] {
  return spy.mock.calls.map((call) => String(call[0]));
}

beforeEach(() => {
  vi.mocked(toast.success).mockClear();
  vi.mocked(toast.error).mockClear();
  useVaultStore.setState({ vaults: [], loading: false, error: null, activeVaultId: 1 });
  deleteImpl = async () => ({ data: {} });
  http = installHttpFakes();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("#1168 AC6 / #800 AC8: vault member and group panels are mounted in the vault UI", () => {
  it("vault admin opens the vault access surface and member/group operations hit the intended vault", async () => {
    await renderPage();

    // No access panel is loaded before a vault is opened.
    expect(getUrls(http.get).some((u) => /\/members$|\/group-access$/.test(u))).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Manage access for Beta Research" }));

    const dialog = await screen.findByRole("dialog", { name: /manage access: beta research/i });
    expect(within(dialog).getByRole("heading", { name: /vault members/i })).toBeInTheDocument();
    expect(within(dialog).getByRole("heading", { name: /group access/i })).toBeInTheDocument();

    // Both panels read the opened vault's access rows.
    await waitFor(() => {
      expect(getUrls(http.get)).toContain("/vaults/2/members");
      expect(getUrls(http.get)).toContain("/vaults/2/group-access");
    });
    await within(dialog).findAllByText("@owner");
    await within(dialog).findAllByText("Analysts");

    // Member operation: add user 42 to the opened vault.
    const userIdInput = within(dialog).getByLabelText("User ID to add as vault member");
    await waitFor(() => expect(userIdInput).not.toBeDisabled());
    fireEvent.change(userIdInput, { target: { value: "42" } });
    fireEvent.click(within(dialog).getByRole("button", { name: /^add$/i }));
    await waitFor(() => {
      expect(http.post).toHaveBeenCalledWith(
        "/vaults/2/members",
        { member_user_id: 42, permission: "read" },
        expect.anything(),
      );
    });
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith("Member added to vault"));

    // Group operation: grant group 7 access to the opened vault.
    const groupIdInput = within(dialog).getByLabelText("Group ID to grant vault access");
    await waitFor(() => expect(groupIdInput).not.toBeDisabled());
    fireEvent.change(groupIdInput, { target: { value: "7" } });
    fireEvent.click(within(dialog).getByRole("button", { name: /^grant$/i }));
    await waitFor(() => {
      expect(http.post).toHaveBeenCalledWith(
        "/vaults/2/group-access",
        { group_id: 7, permission: "read" },
        expect.anything(),
      );
    });

    // Every access request targeted vault 2 and no other vault.
    const accessUrls = [...getUrls(http.get), ...getUrls(http.post)].filter((u) =>
      /\/members|\/group-access/.test(u),
    );
    expect(accessUrls.length).toBeGreaterThanOrEqual(4);
    for (const url of accessUrls) expect(url.startsWith("/vaults/2/")).toBe(true);
  });

  it("read and write members of a vault get no member/group controls", async () => {
    await renderPage();

    // Admin vaults expose the access surface ...
    expect(screen.getByRole("button", { name: "Manage access for Alpha" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Manage access for Empty" })).toBeInTheDocument();
    // ... non-admin vaults do not (backend: member/group mutations and the
    // group-access listing require vault admin).
    expect(screen.queryByRole("button", { name: "Manage access for Gamma" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Manage access for Delta" })).not.toBeInTheDocument();

    expect(screen.queryByRole("heading", { name: /vault members/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /group access/i })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("User ID to add as vault member")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Group ID to grant vault access")).not.toBeInTheDocument();
    expect(getUrls(http.get).some((u) => /^\/vaults\/(3|4)\//.test(u))).toBe(false);
    expect(http.post).not.toHaveBeenCalled();
  });
});

function deleteButtonFor(vaultName: string): HTMLElement {
  let card = screen.getByRole("heading", { name: vaultName }).parentElement;
  while (card && !within(card).queryByTitle("Delete vault")) card = card.parentElement;
  if (!card) throw new Error(`no card for ${vaultName}`);
  return within(card).getByTitle("Delete vault");
}

// The vault grid sits behind the modal (aria-hidden while a dialog is open),
// so card presence is read including hidden nodes.
function vaultCardListed(vaultName: string): boolean {
  return screen.queryByRole("heading", { name: vaultName, hidden: true }) !== null;
}

async function openDeleteDialog(vaultName: string) {
  fireEvent.click(deleteButtonFor(vaultName));
  return screen.findByRole("dialog", { name: "Delete Vault" });
}

describe("#1160 AC4: typed-name confirmation for vault deletion", () => {
  it("keeps the confirm control disabled until the vault's exact name is typed", async () => {
    await renderPage();
    const dialog = await openDeleteDialog("Beta Research");

    const confirm = within(dialog).getByRole("button", { name: "Delete" });
    const nameInput = within(dialog).getByLabelText(/type beta research to confirm/i);
    expect(confirm).toBeDisabled();

    for (const wrong of ["", "beta research", "Beta Researc", "Beta Research ", " Beta Research", "Alpha"]) {
      fireEvent.change(nameInput, { target: { value: wrong } });
      expect(confirm).toBeDisabled();
    }
    // Submitting the form with a non-matching name never deletes.
    fireEvent.submit(nameInput.closest("form")!);
    await act(async () => {});
    expect(http.del).not.toHaveBeenCalled();

    fireEvent.change(nameInput, { target: { value: "Beta Research" } });
    expect(confirm).toBeEnabled();

    // Cancel, then reopen: the typed confirmation does not carry over.
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Delete Vault" })).not.toBeInTheDocument());
    const reopened = await openDeleteDialog("Beta Research");
    expect(within(reopened).getByLabelText(/type beta research to confirm/i)).toHaveValue("");
    expect(within(reopened).getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(http.del).not.toHaveBeenCalled();
  });
});

describe("#1160 AC5: memory-fate prediction before confirmation", () => {
  it.each([
    ["Alpha", "3 vault memories will be permanently deleted with this vault.", "2 personal memories will be kept for their authors and detached from this vault."],
    ["Beta Research", "1 vault memory will be permanently deleted with this vault.", "0 personal memories will be kept for their authors and detached from this vault."],
    ["Empty", "0 vault memories will be permanently deleted with this vault.", "0 personal memories will be kept for their authors and detached from this vault."],
  ])("states the exact counts and approved fates for %s", async (vaultName, vaultLine, personalLine) => {
    await renderPage();
    const dialog = await openDeleteDialog(vaultName);

    // No wording may imply reassignment or preservation of the vault's own memories.
    const text = dialog.textContent ?? "";
    expect(text).not.toMatch(/moved to global/i);
    expect(text).not.toMatch(/reassign/i);
    expect(text).not.toMatch(/memories will be kept and moved/i);
    expect(text).not.toMatch(/vault (memory|memories) will be (kept|moved|preserved)/i);
    expect(within(dialog).getByTestId("delete-vault-memory-fate-vault")).toHaveTextContent(vaultLine);
    expect(within(dialog).getByTestId("delete-vault-memory-fate-personal")).toHaveTextContent(personalLine);
    expect(within(dialog).getByTestId("delete-vault-memory-fate-other")).toHaveTextContent(
      "Global memories and memories in other vaults are not affected.",
    );
    // The prediction is shown before any confirmation is typed or submitted.
    expect(within(dialog).getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(http.del).not.toHaveBeenCalled();
  });

  async function confirmDelete(vaultName: string) {
    const dialog = await openDeleteDialog(vaultName);
    fireEvent.change(within(dialog).getByLabelText(new RegExp(`type ${vaultName} to confirm`, "i")), {
      target: { value: vaultName },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    return dialog;
  }

  it("a delayed delete reports nothing until the server confirms, then removes the vault", async () => {
    const pending = deferred();
    deleteImpl = () => pending.promise;
    await renderPage();

    const dialog = await confirmDelete("Beta Research");
    await waitFor(() => expect(http.del).toHaveBeenCalledWith("/vaults/2"));
    expect(within(dialog).getByRole("button", { name: /deleting/i })).toBeDisabled();
    expect(toast.success).not.toHaveBeenCalled();
    expect(vaultCardListed("Beta Research")).toBe(true);

    await act(async () => {
      pending.resolve({ data: {} });
    });

    await waitFor(() => expect(toast.success).toHaveBeenCalledWith("Vault deleted successfully"));
    expect(toast.error).not.toHaveBeenCalled();
    expect(vaultCardListed("Beta Research")).toBe(false);
    expect(vaultCardListed("Alpha")).toBe(true);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Delete Vault" })).not.toBeInTheDocument());
  });

  it("a rejected delete keeps the vault, reports the failure, and never claims success", async () => {
    deleteImpl = async () => {
      throw new Error("Vault delete failed on the server");
    };
    await renderPage();

    const dialog = await confirmDelete("Beta Research");
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Vault delete failed on the server"));
    expect(http.del).toHaveBeenCalledWith("/vaults/2");
    expect(toast.success).not.toHaveBeenCalled();
    expect(vaultCardListed("Beta Research")).toBe(true);
    expect(useVaultStore.getState().vaults.map((v) => v.id)).toContain(2);
    // The dialog stays open with its prediction so the user can retry or cancel.
    expect(dialog).toBeInTheDocument();
    expect(within(dialog).getByTestId("delete-vault-memory-fate-vault")).toHaveTextContent(
      "1 vault memory will be permanently deleted with this vault.",
    );
    expect(within(dialog).getByRole("button", { name: "Delete" })).toBeEnabled();
  });
});
