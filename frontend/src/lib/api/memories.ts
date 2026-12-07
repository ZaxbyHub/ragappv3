import { apiClient } from "./core";

export interface SearchMemoriesRequest {
  query: string;
  limit?: number;
  filter?: Record<string, unknown>;
}

/**
 * Memory scope (issue #1168): "personal" memories are used only in answers to
 * their author; "vault" memories in answers to every reader of their vault;
 * "global" memories (no vault) are admin-only.
 */
export type MemoryScope = "personal" | "vault" | "global";

export interface MemoryResult {
  id: string;
  content: string;
  // The backend emits an explicit null (not an absent key) when a memory has
  // no metadata — hence `| null`, not just the optional key.
  metadata?: Record<string, unknown> | null;
  score?: number;
  updated_at?: string | null;
  scope?: MemoryScope | null;
  vault_id?: number | null;
}

export interface AddMemoryRequest {
  content: string;
  category?: string;
  tags?: string[];
  source?: string;
  /** Required explicit choice (issue #1168) — never defaulted client-side. */
  scope: MemoryScope;
}

// #780 (L09): POST /memories is typed by the backend MemoryResponse
// ({id, content, metadata, score, importance, expires_at, created_at,
// updated_at}). AddMemoryResponse deliberately aliases the five fields the
// app consumes (MemoryResult) — a strict subset, so no field the backend
// never sends can appear (the phantom direction scripts/
// check_l09_memory_response_fields.py enforces in CI; under-declaring
// backend-only fields is fine for structural typing).
export type AddMemoryResponse = MemoryResult;

export interface SearchMemoriesResponse {
  results: MemoryResult[];
  total: number;
}

export interface UpdateMemoryRequest {
  content?: string;
  category?: string | null;
  tags?: string | null;
  source?: string | null;
  expected_updated_at?: string;
}

export async function searchMemories(
  request: SearchMemoriesRequest,
  signal?: AbortSignal,
  vaultId?: number
): Promise<SearchMemoriesResponse> {
  const body = { ...request, ...(vaultId != null && { vault_id: vaultId }) };
  const response = await apiClient.post<SearchMemoriesResponse>(
    "/memories/search",
    body,
    { signal }
  );
  return response.data;
}

export async function addMemory(
  request: AddMemoryRequest,
  vaultId?: number
): Promise<AddMemoryResponse> {
  // Ensure tags is always an array, never undefined
  const payload = {
    ...request,
    tags: request.tags ?? [],
    ...(vaultId != null && { vault_id: vaultId }),
  };
  const response = await apiClient.post<AddMemoryResponse>("/memories", payload);
  return response.data;
}

export async function deleteMemory(id: string): Promise<void> {
  await apiClient.delete(`/memories/${id}`);
}

export async function updateMemory(id: string, request: UpdateMemoryRequest): Promise<MemoryResult> {
  const response = await apiClient.put<MemoryResult>(`/memories/${id}`, request);
  return response.data;
}

export async function listMemories(vaultId?: number): Promise<{ memories: MemoryResult[] }> {
  const response = await apiClient.get<{ memories: MemoryResult[] }>(
    "/memories",
    vaultId != null ? { params: { vault_id: vaultId } } : undefined
  );
  return response.data;
}
