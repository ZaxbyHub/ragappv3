import { post, type WorkspaceTransport } from './workspaceApi'

export interface RunProfile {
  id: string; label: string; platform: string; image: string; fixture: string
  dependencies: string; required_checks: string[]
}
export interface RunRecord {
  id: string; project_id: string; revision_id: string; manifest_digest: string
  state: string; verified: boolean; profile: RunProfile
  paths: string[]; chain_root: string; repair_of: string | null; attempt: number
  checks: { id: string; outcome: string }[]; cleanup_verified: boolean; exit_code: number | null
  created_at: number | null; finished_at: number | null; duration_ms: number | null
}
export const runApi = (transport: WorkspaceTransport) => ({
  profiles: async () => (await transport.request<{ execution: RunProfile[] }>('/tools')).execution,
  list: (project: string) => transport.request<RunRecord[]>(`/projects/${project}/runs`),
  start: (project: string, revision: string, profile: string, paths: string[], repairOf: string | null) =>
    transport.request<RunRecord>('/runs', post({ project_id: project, revision_id: revision, profile, paths, repair_of: repairOf })),
  repair: (id: string, model: string, path: string, revisionId: string, signal?: AbortSignal) =>
    transport.request<RunRecord>(`/runs/${id}/repair`, {
      ...post({ model, path, revision_id: revisionId }),
      signal,
    }),
  get: (id: string) => transport.request<RunRecord>(`/runs/${id}`),
  cancel: (id: string) => transport.request<RunRecord>(`/runs/${id}/cancel`, post({})),
  frame: (id: string) => transport.download(`/runs/${id}/frame`),
  input: (id: string, event: object) => transport.request(`/runs/${id}/input`, post(event)),
})
