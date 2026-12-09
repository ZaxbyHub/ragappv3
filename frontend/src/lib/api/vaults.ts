import { apiClient } from "./core";

export interface Vault {
  id: number;
  name: string;
  description: string;
  created_at: string;
  updated_at: string;
  file_count: number;
  /** Documents actually retrievable by chat (files.status='indexed' — the
   * same admission unscoped retrieval applies). file_count counts every row
   * including pending/failed uploads, so "has content to chat over" checks
   * must read THIS field (issue #1153 AC4). */
  indexed_file_count: number;
  memory_count: number;
  /** Vault-scoped memories (incl. migrated ones) carrying this vault — a
   * confirmed vault deletion DELETES these (issue #1168 AC4). */
  vault_memory_count: number;
  /** Personal memories carrying this vault — a confirmed vault deletion
   * PRESERVES these and detaches them from the vault (issue #1168 AC4). */
  personal_memory_count: number;
  session_count: number;
  org_id: number | null;
  current_user_permission?: "read" | "write" | "admin" | null;
  enrichment_enabled?: boolean | null;
  effective_enrichment_enabled: boolean;
  multimodal_provider_enabled?: boolean | null;
  effective_multimodal_enabled: boolean;
}

export interface VaultListResponse {
  vaults: Vault[];
  /** Exact count of vaults the caller is authorized to see (issue #725). */
  total?: number;
  /** True when the 1000-row response cap dropped authorized rows (#725). */
  truncated?: boolean;
}

export interface VaultCreateRequest {
  name: string;
  description?: string;
  org_id?: number | null;
}

export interface VaultUpdateRequest {
  name?: string;
  description?: string;
  /** Organization adoption (org-less vaults only); sent only when the user picked one. */
  org_id?: number;
}

export interface VaultEnrichmentToggleRequest {
  enabled: boolean | null;
}

export interface VaultMultimodalToggleRequest {
  enabled: boolean | null;
}

export async function listVaults(): Promise<VaultListResponse> {
  const response = await apiClient.get<VaultListResponse>("/vaults");
  return response.data;
}

export async function listAccessibleVaults(): Promise<VaultListResponse> {
  const response = await apiClient.get<VaultListResponse>("/vaults/accessible");
  return response.data;
}

export async function getVault(id: number): Promise<Vault> {
  const response = await apiClient.get<Vault>(`/vaults/${id}`);
  return response.data;
}

export async function createVault(request: VaultCreateRequest): Promise<Vault> {
  const response = await apiClient.post<Vault>("/vaults", request);
  return response.data;
}

export async function updateVault(id: number, request: VaultUpdateRequest): Promise<Vault> {
  const response = await apiClient.put<Vault>(`/vaults/${id}`, request);
  return response.data;
}

export async function deleteVault(id: number): Promise<void> {
  await apiClient.delete(`/vaults/${id}`);
}

export async function toggleVaultEnrichment(
  vaultId: number,
  request: VaultEnrichmentToggleRequest,
): Promise<Vault> {
  const response = await apiClient.put<Vault>(
    `/vaults/${vaultId}/enrichment-toggle`,
    request,
  );
  return response.data;
}

export async function toggleVaultMultimodalProvider(
  vaultId: number,
  request: VaultMultimodalToggleRequest,
): Promise<Vault> {
  const response = await apiClient.put<Vault>(
    `/vaults/${vaultId}/multimodal-provider-toggle`,
    request,
  );
  return response.data;
}
