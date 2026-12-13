/**
 * Vault-scoped activity API (issues #1157 / #1158, audit 2026-11-15).
 *
 * One read aggregates every background-job family for exactly the vaults
 * the caller can read — the endpoint the Activity tray polls once per tick
 * instead of the per-family, per-vault fan-out.
 */
import apiClient from "./core";

export type ActivityJobFamily =
  | "ingest"
  | "wiki"
  | "kms"
  | "draft-room"
  | "reindex";

/** One job row, whatever the family (family-specific fields are null
 * outside their family; `vault_id` is null only for admin-visible global
 * reindex rows; `progress_percent` is a float). */
export type CompileActivityState = "unknown" | "skipped" | "cancelled" | "failed" | "waiting" | "completed_without_article" | "available";

export interface ActivityCompileOutcome {
  state: CompileActivityState;
  url: string | null;
}

export interface UploadActivityAttempt {
  attempt_number: number;
  origin: string;
  original_filename: string;
  started_at: string;
  status: string;
  lease_started_at: string | null;
  next_retry_at: string | null;
}

export interface UploadActivityGroup {
  total_count: number;
  active_count?: number;
  unresolved_failure_count: number;
  partial: boolean;
}

export interface UploadActivity {
  upload_group_key?: string | null;
  upload_group?: UploadActivityGroup | null;
  attempt_number?: number | null;
  attempt_origin?: string | null;
  original_filename?: string | null;
  lease_started_at?: string | null;
  next_retry_at?: string | null;
  retry_ready_now?: boolean;
  attempts?: UploadActivityAttempt[] | null;
  attempts_partial?: boolean;
  historical_upload?: boolean | null;
  compile?: {
    wiki?: ActivityCompileOutcome | null;
    kms?: ActivityCompileOutcome | null;
  } | null;
}

export interface ActivityJob extends UploadActivity {
  family: ActivityJobFamily;
  id: number;
  vault_id: number | null;
  status: string;
  title: string;
  created_at: string | null;
  completed_at: string | null;
  draft_id: number | null;
  file_id: string | null;
  active_stage: string | null;
  phase: string | null;
  phase_message: string | null;
  progress_percent: number | null;
  processed_units: number | null;
  total_units: number | null;
  unit_label: string | null;
  error: string | null;
}

export interface ActivityJobsResponse {
  jobs: ActivityJob[];
  upload_history?: ActivityJob[];
  change_token: string;
  changed: boolean;
}

export interface GetActivityJobsOptions {
  /** Bounded per-family page (server default 50). */
  limit?: number;
  signal?: AbortSignal;
}

export async function getActivityJobs(
  options: GetActivityJobsOptions = {}
): Promise<ActivityJobsResponse> {
  const response = await apiClient.get<ActivityJobsResponse>("/activity/jobs", {
    params: options.limit != null ? { limit: options.limit } : undefined,
    signal: options.signal,
  });
  return response.data;
}
