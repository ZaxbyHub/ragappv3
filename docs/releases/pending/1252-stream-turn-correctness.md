# Stream turn correctness and reset isolation (#1252)

## Behavior

- A fresh durable turn resets its old event log before admission. A rejected turn therefore emits only its new rejection frames. Completed turns are pruned while another producer's in-flight frames remain available.
- A failed reset stops generation before chat admission or durable user prewrite. In-process readers attached to that generation close without reading old frames. Reconnects after the producer retires also close while a process-local failure tombstone is present. A later successful reset clears the tombstone.
- Distilled sentence provenance stays with the generator across separate task advances. Empty fallback chains record failure metrics on both streaming and non-streaming paths; actual provider statuses such as `incomplete` and `deadline_exceeded` remain intact.
- Wiki compile receives the sanitized canonical answer and is skipped when that answer is empty. An error chunk on the non-stream route returns the generic 503 response. Instant mode skips the query planner through the existing transformation skip flag.

## Rollout limits

- The reset lock, producer registry, and failure tombstones are process-local. The Docker deployment runs one worker, but multi-worker native deployments need shared generation coordination to guarantee the same behavior across workers.
- Tombstones last for the worker lifetime and grow by one key per distinct failed turn during a sustained database outage. A successful retry of the same turn removes its key. After a worker restart, an old on-disk log can still be replayed if the reset had failed before the restart; there is no persistent failure marker in this change.
- This change does not add a migration. Rollback restores the prior event-log reset and replay behavior.
