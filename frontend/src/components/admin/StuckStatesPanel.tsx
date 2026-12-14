import { useEffect, useRef, useState } from "react";
import { useInRouterContext, useSearchParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import apiClient from "@/lib/api/core";

interface StuckStates {
  last_refreshed_at: string;
  vector_delete_count: number;
  vector_deletes: { id: number; file_id: number }[];
  lease_job_count: number;
  lease_jobs_by_queue: { queue: string; count: number }[];
  draft_job_count: number;
  draft_jobs: { id: number; draft_id: number }[];
}

interface StuckStateRecord {
  kind: "vector-delete" | "draft-job";
  record_id: number;
  attempts: number;
  attempt_cap: number;
  file_id: number | null;
  vault_id: number | null;
  draft_id: number | null;
  job_type: string | null;
}

export function StuckStatesPanel() {
  const inRouter = useInRouterContext();
  return inRouter ? <RoutedStuckStatesPanel /> : <StuckStatesPanelContent selectedRecord={null} />;
}

function RoutedStuckStatesPanel() {
  const [searchParams] = useSearchParams();
  return <StuckStatesPanelContent selectedRecord={searchParams.get("stuckRecord")} />;
}

function StuckStatesPanelContent({ selectedRecord }: { selectedRecord: string | null }) {
  const [snapshot, setSnapshot] = useState<StuckStates>();
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [record, setRecord] = useState<StuckStateRecord>();
  const [recordUnavailable, setRecordUnavailable] = useState(false);
  const [recordLoadFailed, setRecordLoadFailed] = useState(false);
  const flight = useRef<AbortController | null>(null);
  useEffect(() => () => flight.current?.abort(), []);

  useEffect(() => {
    if (!selectedRecord) {
      setRecord(undefined);
      setRecordUnavailable(false);
      setRecordLoadFailed(false);
      return;
    }
    const match = /^(vector-delete|draft-job):([1-9]\d*)$/.exec(selectedRecord);
    if (!match) {
      setRecord(undefined);
      setRecordUnavailable(true);
      setRecordLoadFailed(false);
      return;
    }

    const [, kind, recordId] = match;
    const controller = new AbortController();
    setRecord(undefined);
    setRecordUnavailable(false);
    setRecordLoadFailed(false);
    void apiClient.get<StuckStateRecord>(
      `/admin/stuck-states/records/${kind}/${recordId}`,
      { signal: controller.signal },
    ).then((response) => {
      if (!controller.signal.aborted) setRecord(response.data);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      const status = typeof error === "object" && error !== null && "response" in error
        ? (error as { response?: { status?: number } }).response?.status
        : undefined;
      if (status === 404) setRecordUnavailable(true);
      else setRecordLoadFailed(true);
    });
    return () => controller.abort();
  }, [selectedRecord]);

  const refresh = async () => {
    if (flight.current) return;
    const controller = new AbortController();
    flight.current = controller;
    setLoading(true);
    setFailed(false);
    try {
      const result = await apiClient.get<StuckStates>("/admin/stuck-states", { signal: controller.signal });
      if (!controller.signal.aborted) setSnapshot(result.data);
    } catch {
      if (!controller.signal.aborted) setFailed(true);
    } finally {
      if (flight.current === controller) flight.current = null;
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  return (
    <Card>
      <CardHeader><CardTitle>Jobs that need attention</CardTitle></CardHeader>
      <CardContent className="space-y-2">
        <Button size="sm" variant="outline" disabled={loading} onClick={() => void refresh()}>
          {snapshot ? "Refresh stuck jobs" : "Check stuck jobs"}
        </Button>
        <p role="status" className={loading ? undefined : "sr-only"}>
          {loading ? "Checking stuck jobs…" : snapshot && !failed ?
            `Stuck jobs checked. ${snapshot.vector_delete_count + snapshot.lease_job_count + snapshot.draft_job_count} need attention.` : ""}
        </p>
        {failed && <p role="alert">Could not refresh stuck jobs.</p>}
        {selectedRecord && (
          <section aria-label="Stuck job diagnostic" className="rounded border p-3">
            {record ? (
              <>
                <h3 className="font-medium">
                  {record.kind === "vector-delete" ? "Vector deletion cleanup" : "Draft job"} record {record.record_id}
                </h3>
                {record.kind === "vector-delete" ? (
                  <p>File identifier {record.file_id}</p>
                ) : (
                  <p>Draft identifier {record.draft_id} · {record.job_type}</p>
                )}
                <p>Attempts {record.attempts} of {record.attempt_cap}</p>
              </>
            ) : recordUnavailable ? (
              <p role="status">This diagnostic record is unavailable because it no longer meets the stuck-state criteria.</p>
            ) : recordLoadFailed ? (
              <p role="alert">Could not load this diagnostic record. Try reopening it after refreshing the stuck jobs.</p>
            ) : (
              <p role="status">Loading diagnostic record…</p>
            )}
          </section>
        )}
        {snapshot && (
          <>
            <p>Last refreshed <time dateTime={snapshot.last_refreshed_at}>{new Date(snapshot.last_refreshed_at).toLocaleString()}</time></p>
            {snapshot.vector_delete_count + snapshot.lease_job_count + snapshot.draft_job_count === 0 ? (
              <p>Nothing needs attention.</p>
            ) : (
              <>
                <p>Vector deletes {snapshot.vector_delete_count}</p>
                <ul aria-label="Affected documents">
                  {snapshot.vector_deletes.map(({ id, file_id }) => (
                    <li key={id}>
                      <a className="underline" href={`?tab=maintenance&stuckRecord=vector-delete:${id}`}>
                        Vector cleanup record {id} for file {file_id}
                      </a>
                    </li>
                  ))}
                </ul>
                {snapshot.vector_deletes.length < snapshot.vector_delete_count && (
                  <p>Showing {snapshot.vector_deletes.length} of {snapshot.vector_delete_count} vector cleanup records.</p>
                )}
                <p>Capped queue jobs {snapshot.lease_job_count}</p>
                <ul aria-label="Queues">
                  {snapshot.lease_jobs_by_queue.map(({ queue, count }) => <li key={queue}>{queue} {count}</li>)}
                </ul>
                <p>Lease job counts are grouped by queue and do not have individual diagnostic links.</p>
                <p>Capped draft jobs {snapshot.draft_job_count}</p>
                <ul aria-label="Affected drafts">
                  {snapshot.draft_jobs.map(({ id, draft_id }) => (
                    <li key={id}>
                      <a className="underline" href={`?tab=maintenance&stuckRecord=draft-job:${id}`}>
                        Draft job record {id} for draft {draft_id}
                      </a>
                    </li>
                  ))}
                </ul>
                {snapshot.draft_jobs.length < snapshot.draft_job_count && (
                  <p>Showing {snapshot.draft_jobs.length} of {snapshot.draft_job_count} draft job records.</p>
                )}
              </>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
