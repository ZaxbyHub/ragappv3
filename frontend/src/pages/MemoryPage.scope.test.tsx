/**
 * Issue #1168 AC3 — adding a memory requires an explicit choice between
 * personal and vault scope.
 *
 * Real MemoryPage + real useMemoryCrud; only the data edges (api barrel,
 * search hook, vault store) are mocked, so the assertions cover the form,
 * the hook's guard, and the exact payload handed to addMemory.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, act, within } from "@testing-library/react";
import "@testing-library/jest-dom";
import { toast } from "sonner";

vi.mock("@/lib/api", () => ({
  addMemory: vi.fn(),
  deleteMemory: vi.fn(),
  updateMemory: vi.fn(),
  promoteMemoryToWiki: vi.fn(),
  getMemoryWikiStatus: vi.fn(),
  batchMemoryWikiStatus: vi.fn().mockResolvedValue({}),
}));

const mockMemories = vi.hoisted(() => ({ current: [] as unknown[] }));
const mockVaults = vi.hoisted(() => ({ current: undefined as unknown[] | undefined }));

vi.mock("@/hooks/useMemorySearch", () => ({
  useMemorySearch: vi.fn(() => ({
    memories: mockMemories.current,
    searchQuery: "",
    setSearchQuery: vi.fn(),
    loading: false,
    handleSearch: vi.fn().mockResolvedValue(undefined),
  })),
}));

vi.mock("@/stores/useVaultStore", () => ({
  useVaultStore: () => ({ activeVaultId: 7, vaults: mockVaults.current }),
}));

vi.mock("@/components/vault/VaultSelector", () => ({
  VaultSelector: () => <div data-testid="vault-selector">VaultSelector</div>,
}));

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

import MemoryPage from "@/pages/MemoryPage";
import { addMemory, promoteMemoryToWiki } from "@/lib/api";

const addMock = vi.mocked(addMemory);
const flush = () => act(async () => {});

beforeEach(() => {
  vi.clearAllMocks();
  mockMemories.current = [];
  mockVaults.current = undefined;
  addMock.mockResolvedValue({ id: "m-1", content: "x" });
});

function openForm(content: string) {
  render(<MemoryPage />);
  fireEvent.click(screen.getByRole("button", { name: /add memory/i }));
  const textarea = screen.getByLabelText(/^content \*$/i);
  fireEvent.change(textarea, { target: { value: content } });
  const group = screen.getByRole("radiogroup", { name: /who can use this memory/i });
  // The form's own submit button (the header action is the first match).
  const buttons = screen.getAllByRole("button", { name: /add memory/i });
  const submit = buttons[buttons.length - 1];
  return { textarea, group, submit };
}

describe("MemoryPage scope choice (#1168 AC3)", () => {
  it("offers personal and vault with nothing pre-selected and blocks submit until one is chosen", async () => {
    const { textarea, group, submit } = openForm("Our deploy window is Tuesday");

    const personal = within(group).getByRole("radio", { name: /only me \(personal\)/i });
    const vault = within(group).getByRole("radio", { name: /this vault/i });
    expect(personal).not.toBeChecked();
    expect(vault).not.toBeChecked();
    expect(group).toHaveAttribute("aria-required", "true");

    // The button cannot submit without a choice...
    expect(submit).toBeDisabled();
    fireEvent.click(submit);
    // ...and neither can the Ctrl+Enter shortcut: it explains instead.
    fireEvent.keyDown(textarea, { key: "Enter", ctrlKey: true });
    await flush();
    expect(addMock).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledWith(
      expect.stringMatching(/choose who can use this memory/i)
    );
  });

  it("submits the personal choice with the active vault", async () => {
    const { group, submit } = openForm("I prefer metric units");
    fireEvent.click(within(group).getByRole("radio", { name: /only me \(personal\)/i }));
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    await flush();

    expect(addMock).toHaveBeenCalledTimes(1);
    expect(addMock).toHaveBeenCalledWith(
      expect.objectContaining({ content: "I prefer metric units", scope: "personal" }),
      7
    );
  });

  it("submits the vault choice and requires a fresh choice for the next memory", async () => {
    const { group, submit } = openForm("The vault's style guide is APA");
    fireEvent.click(within(group).getByRole("radio", { name: /this vault/i }));
    fireEvent.click(submit);
    await flush();

    expect(addMock).toHaveBeenCalledWith(
      expect.objectContaining({ content: "The vault's style guide is APA", scope: "vault" }),
      7
    );
    expect(toast.success).toHaveBeenCalled();

    // Re-open the form: the previous choice is not carried over as a default.
    fireEvent.click(screen.getByRole("button", { name: /add memory/i }));
    const nextGroup = screen.getByRole("radiogroup", { name: /who can use this memory/i });
    for (const radio of within(nextGroup).getAllByRole("radio")) {
      expect(radio).not.toBeChecked();
    }
    fireEvent.change(screen.getByLabelText(/^content \*$/i), {
      target: { value: "second memory" },
    });
    const buttons = screen.getAllByRole("button", { name: /add memory/i });
    expect(buttons[buttons.length - 1]).toBeDisabled();
  });

  it("labels each memory's scope and keeps personal memories out of the vault wiki", async () => {
    mockMemories.current = [
      { id: "1", content: "mine only", metadata: null, scope: "personal", vault_id: 7 },
      { id: "2", content: "shared with the vault", metadata: null, scope: "vault", vault_id: 7 },
    ];
    render(<MemoryPage />);
    await flush();

    const personalCard = screen.getByText("mine only").closest("div.flex-1") as HTMLElement;
    const vaultCard = screen.getByText("shared with the vault").closest("div.flex-1") as HTMLElement;
    expect(within(personalCard).getByText("Personal")).toBeInTheDocument();
    expect(within(vaultCard).getByText("Vault")).toBeInTheDocument();

    const promoteButtons = screen.getAllByRole("button", { name: /promote to wiki/i });
    expect(promoteButtons[0]).toBeDisabled();
    expect(promoteButtons[1]).toBeEnabled();
    fireEvent.click(promoteButtons[0]);
    await flush();
    expect(vi.mocked(promoteMemoryToWiki)).not.toHaveBeenCalled();
  });
});

// Review finding F3: a vault memory needs WRITE on the vault (the backend
// answers 403 otherwise), so a read-only member must not be offered it.
describe("MemoryPage scope choice for a read-only vault member (review F3)", () => {
  it("disables 'This vault' with an explanation and still allows a personal memory", async () => {
    mockVaults.current = [{ id: 7, name: "Docs", current_user_permission: "read" }];
    const { group, submit } = openForm("My own note");

    const vault = within(group).getByRole("radio", { name: /this vault/i });
    expect(vault).toBeDisabled();
    // The reason is announced with the option, not left to a 403 toast.
    const explanation = screen.getByText(/read-only access/i);
    expect(vault).toHaveAttribute("aria-describedby", explanation.id);
    fireEvent.click(vault);
    expect(vault).not.toBeChecked();

    const personal = within(group).getByRole("radio", { name: /only me \(personal\)/i });
    expect(personal).toBeEnabled();
    fireEvent.click(personal);
    fireEvent.click(submit);
    await flush();
    expect(addMock).toHaveBeenCalledWith(
      expect.objectContaining({ content: "My own note", scope: "personal" }),
      7
    );
  });

  it.each(["write", "admin"])("keeps 'This vault' available with %s permission", (permission) => {
    mockVaults.current = [{ id: 7, name: "Docs", current_user_permission: permission }];
    const { group } = openForm("Shared note");
    expect(within(group).getByRole("radio", { name: /this vault/i })).toBeEnabled();
    expect(screen.queryByText(/read-only access/i)).toBeNull();
  });
});
