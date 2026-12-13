# Upload attempt history and stuck jobs

Activity groups recent files from a multi-file upload and shows each visible file outcome and the unresolved failure count. A file history is tied to the accepted upload or retry. It can show the original filename, the attempt number, and the durable job's current lease age or next retry. Where the server cannot establish which attempt produced a compile result, it reports an unknown outcome. Older files without recorded attempts remain visible through the existing live Activity feed.

Administrators can check capped vector deletes, jobs, and draft jobs from Settings → Maintenance. Totals use the configured job attempt cap at the time of the check and are separate from application readiness. Detail lists are bounded. Re-running the check does not retry jobs or change their state.
