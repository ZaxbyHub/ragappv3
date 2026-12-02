import { create } from "zustand";
import type { Vault } from "@/lib/api";
import { listAccessibleVaults, createVault, updateVault, deleteVault } from "@/lib/api";
import type { VaultCreateRequest, VaultUpdateRequest } from "@/lib/api";

// Defer localStorage access to avoid errors in test environments where setup hasn't run yet
const getInitialVaultId = () => {
  if (typeof window === 'undefined') return null;
  const storedVaultId = localStorage.getItem("kv_active_vault_id");
  const parsed = storedVaultId ? parseInt(storedVaultId, 10) : NaN;
  return Number.isNaN(parsed) ? null : parsed;
};

export interface VaultState {
  // State
  vaults: Vault[];
  activeVaultId: number | null;
  loading: boolean;
  error: string | null;
  // Actions
  fetchVaults: () => Promise<void>;
  setActiveVault: (id: number | null) => void;
  addVault: (request: VaultCreateRequest) => Promise<Vault>;
  editVault: (id: number, request: VaultUpdateRequest) => Promise<Vault>;
  removeVault: (id: number) => Promise<void>;
  getActiveVault: () => Vault | undefined;
}

export const useVaultStore = create<VaultState>((set, get) => ({
  // Initial state
  vaults: [],
  activeVaultId: getInitialVaultId(),
  loading: false,
  error: null,

  // Actions
  fetchVaults: async () => {
    set({ loading: true, error: null });
    try {
      const data = await listAccessibleVaults();
      const vaults = data.vaults ?? [];
      // Validate that the persisted activeVaultId is still accessible.
      // If not, auto-select the first vault or clear to null.
      const currentId = get().activeVaultId;
      // null is a valid "All Vaults" selection — only replace a non-null ID that
      // no longer exists in the fetched vault list (e.g. vault was deleted).
      const isValid = currentId === null || vaults.some((v) => v.id === currentId);
      // Issue #1254 (U-22): a first run (no persisted choice at all — an
      // explicit "All Vaults" choice is persisted as "all") lands in a
      // concrete vault, preferring the first one that has documents. A
      // throwing storage read counts as "no persisted choice".
      let hasPersistedChoice = false;
      try {
        hasPersistedChoice = localStorage.getItem("kv_active_vault_id") !== null;
      } catch {
        hasPersistedChoice = false;
      }
      const firstRunVault =
        currentId === null && !hasPersistedChoice && vaults.length > 0
          ? (vaults.find((v) => (v.indexed_file_count ?? v.file_count ?? 0) > 0) ?? vaults[0])
          : undefined;
      // Commit the state slice first, pure of side effects (#780): persisting
      // the corrected selection below is best-effort, so a storage failure
      // (e.g. QuotaExceededError) must not discard an already-successful fetch.
      set(
        firstRunVault
          ? { vaults, activeVaultId: firstRunVault.id, loading: false, error: null }
          : isValid
            ? { vaults, loading: false, error: null }
            : { vaults, activeVaultId: vaults[0]?.id ?? null, loading: false, error: null },
      );
      if (firstRunVault) {
        try {
          get().setActiveVault(firstRunVault.id);
        } catch {
          // localStorage unavailable: keep the in-memory first-run selection.
        }
      }
      if (!isValid) {
        // Same pattern addVault uses (59f387b3): the state above already
        // reflects the correction; the persisted selection is secondary.
        try {
          // Issue #1254: with no vault to fall back to, remove the key rather
          // than persisting an explicit "all" the user never chose.
          if (vaults[0]) get().setActiveVault(vaults[0].id);
          else localStorage.removeItem("kv_active_vault_id");
        } catch {
          // localStorage unavailable (quota/private mode): keep the corrected
          // in-memory selection.
        }
      }
    } catch (err) {
      const errorMessage = err instanceof Error ? err.message : "Failed to fetch vaults";
      set({ error: errorMessage, loading: false });
    }
  },

  setActiveVault: (id: number | null) => {
    if (id === null) {
      // Issue #1254: an explicit "All Vaults" choice is persisted as "all" so
      // it is distinguishable from a first run (key absent); getInitialVaultId
      // parses "all" back to null. Review F-004: the choice is committed
      // first and persisted best-effort (#780 pattern), so a throwing
      // storage (quota, private mode) never makes the All Vaults click throw.
      set({ activeVaultId: null });
      try {
        localStorage.setItem("kv_active_vault_id", "all");
      } catch {
        // localStorage unavailable: keep the in-memory All Vaults choice.
      }
      return;
    }
    // A concrete vault: the storage write happens BEFORE the state set, so a
    // throwing caller gets NEITHER the persistence NOR the in-memory change.
    // Callers that wrap this in a best-effort try/catch (fetchVaults below,
    // addVault) must therefore commit the corrected state slice FIRST — the
    // guard only contains the persistence failure, never the state change.
    localStorage.setItem("kv_active_vault_id", String(id));
    set({ activeVaultId: id });
  },

  addVault: async (request: VaultCreateRequest) => {
    const newVault = await createVault(request);
    set((state) => ({ vaults: [...state.vaults, newVault] }));
    // Select the vault we just created: uploads and chat snapshot activeVaultId,
    // so leaving the previous selection active silently targets the wrong vault
    // for everything the user does right after creating a new one. Selection is
    // best-effort — the vault itself is already created server-side, so a
    // storage failure here must not fail the create.
    try {
      get().setActiveVault(newVault.id);
    } catch {
      // localStorage unavailable (quota/private mode): keep the vault, leave
      // the previous selection active.
    }
    return newVault;
  },

  editVault: async (id: number, request: VaultUpdateRequest) => {
    const updatedVault = await updateVault(id, request);
    set((state) => ({ vaults: state.vaults.map((v) => (v.id === id ? updatedVault : v)) }));
    return updatedVault;
  },

  removeVault: async (id: number) => {
    await deleteVault(id);
    // The vault is already deleted server-side, so the state update is pure
    // and the persisted-selection clear below is best-effort (#780): a
    // storage failure must not reject the removal after the delete succeeded.
    const { vaults, activeVaultId } = get();
    const isActiveVault = activeVaultId === id;
    set({
      vaults: vaults.filter((v) => v.id !== id),
      ...(isActiveVault && { activeVaultId: null }),
    });
    if (isActiveVault) {
      // Issue #1254: remove the key directly (NOT setActiveVault(null), which
      // now persists an explicit "all"), so a deleted selection re-enters the
      // first-run rule on the next fetch.
      try {
        localStorage.removeItem("kv_active_vault_id");
      } catch {
        // localStorage unavailable: the in-memory selection is already cleared.
      }
    }
  },

  getActiveVault: () => {
    const { vaults, activeVaultId } = get();
    if (!vaults || !Array.isArray(vaults)) return undefined;
    return vaults.find((v) => v.id === activeVaultId);
  },
}));
