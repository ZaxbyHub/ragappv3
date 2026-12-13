import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import apiClient from "@/lib/api/core";

interface StuckStates {
  last_refreshed_at: string;
  vector_delete_count: number;
  vector_deletes: { file_id: number }[];
  lease_job_count: number;
  lease_jobs_by_queue: { queue: string; count: number }[];
  draft_job_count: number;
  draft_jobs: { id: number; draft_id: number }[];
}

export function StuckStatesPanel() {
  const [snapshot, setSnapshot] = useState<StuckStates>();
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const flight = useRef<AbortController | null>(null);
  useEffect(() => () => flight.current?.abort(), []);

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
        {snapshot && (
          <>
            <p>Last refreshed <time dateTime={snapshot.last_refreshed_at}>{new Date(snapshot.last_refreshed_at).toLocaleString()}</time></p>
            {snapshot.vector_delete_count + snapshot.lease_job_count + snapshot.draft_job_count === 0 ? (
              <p>Nothing needs attention.</p>
            ) : (
              <>
                <p>Vector deletes {snapshot.vector_delete_count}</p>
                <ul aria-label="Affected documents">
                  {snapshot.vector_deletes.map(({ file_id }) => (
                    <li key={file_id}><Link className="underline" to={`/documents/${file_id}`}>Document {file_id}</Link></li>
                  ))}
                </ul>
                {snapshot.vector_deletes.length < snapshot.vector_delete_count && <p>Showing the most recent affected documents.</p>}
                <p>Capped queue jobs {snapshot.lease_job_count}</p>
                <ul aria-label="Queues">
                  {snapshot.lease_jobs_by_queue.map(({ queue, count }) => <li key={queue}>{queue} {count}</li>)}
                </ul>
                <p>Capped draft jobs {snapshot.draft_job_count}</p>
                <ul aria-label="Affected drafts">
                  {snapshot.draft_jobs.map(({ id, draft_id }) => (
                    <li key={id}><Link className="underline" to={`/draft-room/${draft_id}`}>Draft {draft_id}</Link></li>
                  ))}
                </ul>
                {snapshot.draft_jobs.length < snapshot.draft_job_count && <p>Showing the most recent affected draft jobs.</p>}
              </>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
