// frontend/src/stores/useVaultStore.firstRunDefault.test.ts
// Issue #1254 (U-22, Design 11): a first-run user (no persisted vault choice
// at all) lands in a concrete vault — the first one that has documents —
// instead of the "All Vaults" dead end, while an EXPLICIT "All Vaults" choice
// is persisted as kv_active_vault_id = "all" and survives a reload + refetch.
//
// API mocked at the store's import boundary and localStorage given the
// Map-backed mock (useVaultStore.selection-guardrails.test.ts pattern).

import { describe, it, expect, vi, beforeEach } from "vitest";
import type { Vault } from "@/lib/api";

const { listAccessibleVaultsMock } = vi.hoisted(() => ({
  listAccessibleVaultsMock: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  listAccessibleVaults: listAccessibleVaultsMock,
}));

function makeVault(id: number, indexedFileCount: number): Vault {
  return {
    id,
    name: `Vault ${id}`,
    description: "",
    created_at: "2026-09-01T00:00:00Z",
    updated_at: "2026-09-01T00:00:00Z",
    file_count: indexedFileCount,
    indexed_file_count: indexedFileCount,
    memory_count: 0,
    session_count: 0,
    org_id: null,
    effective_enrichment_enabled: true,
    effective_multimodal_enabled: true,
  } as Vault;
}

describe("useVaultStore first-run default (issue #1254)", () => {
  const storage = new Map<string, string>();

  beforeEach(() => {
    vi.clearAllMocks();
    vi.resetModules();
    storage.clear();
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => storage.get(key) ?? null);
    vi.mocked(localStorage.setItem).mockImplementation((key: string, value: string) => {
      storage.set(key, value);
    });
    vi.mocked(localStorage.removeItem).mockImplementation((key: string) => {
      storage.delete(key);
    });
  });

  it("first run with no persisted choice selects the first vault that has documents", async () => {
    const { useVaultStore } = await import("./useVaultStore");
    useVaultStore.setState({ vaults: [], activeVaultId: null, loading: false, error: null });
    listAccessibleVaultsMock.mockResolvedValue({
      vaults: [makeVault(1, 0), makeVault(2, 3)],
    });
    expect(storage.has("kv_active_vault_id")).toBe(false);

    await useVaultStore.getState().fetchVaults();

    expect(useVaultStore.getState().activeVaultId).toBe(2);
    expect(storage.get("kv_active_vault_id")).toBe("2");
  });

  it("an explicit All Vaults choice survives reload and refetch", async () => {
    const first = await import("./useVaultStore");
    first.useVaultStore.setState({ vaults: [], activeVaultId: 2, loading: false, error: null });
    first.useVaultStore.getState().setActiveVault(null);
    expect(storage.get("kv_active_vault_id")).toBe("all");

    // Reload: a fresh module instance re-reads the persisted choice.
    vi.resetModules();
    const reloaded = await import("./useVaultStore");
    expect(reloaded.useVaultStore).not.toBe(first.useVaultStore);
    expect(reloaded.useVaultStore.getState().activeVaultId).toBeNull();

    listAccessibleVaultsMock.mockResolvedValue({
      vaults: [makeVault(1, 0), makeVault(2, 3)],
    });
    await reloaded.useVaultStore.getState().fetchVaults();

    expect(reloaded.useVaultStore.getState().activeVaultId).toBeNull();
    expect(storage.get("kv_active_vault_id")).toBe("all");
  });
});
