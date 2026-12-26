# Vector index switchover and startup recovery

Startup now waits for vector table initialization to finish, including recovery
from a retained embedding-dimension staging table. If your deployment enforces
a startup deadline, allow enough time to recover large indexes. Startup logs
mark the beginning and end of retained staging reconciliation.

During embedding-dimension switchover and managed recovery, vector table proof
calculation runs in a worker thread and processes rows in small batches.
