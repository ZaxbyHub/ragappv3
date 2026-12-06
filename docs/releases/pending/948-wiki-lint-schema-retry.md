# Wiki lint schema and retry handling

Wiki lint writers now report a named schema error when the findings table
cannot store producer origin. A rejected invalidation leaves claim state
untouched and the calling operation can roll back its transaction. Run the
normal startup migrations to completion before retrying the operation.

Single-document and selected batch deletions commit wiki invalidation with
the file row change. If that transaction fails, the original file and vector
chunks are retained. After commit, a durable queue entry lets background
cleanup retry any failed vector deletion.

Retrying an uncited query compile can restore a missing compiler finding
after its claim was saved. The retry preserves any existing disposition for
that compiler finding.

The origin upgrade takes SQLite's writer lock before examining or recovering
the legacy table. Workers on this version can start concurrently. A worker
that hits the existing SQLite lock timeout can retry after the upgrader
finishes. Drain older workers before a legacy schema upgrade, because earlier
versions can still decide to rebuild outside that lock. If the integrity
check fails, the upgrade rolls back the table swap and records the failure
when SQLite permits the journal write.
