## Model probe and circuit breaker synchronization (#978)

When one model probe is testing a shared provider host after its cooldown, the
other model entries in deep health can return a deferred status with no error.
That status means the check produced no availability result. Check the model
again after the active trial finishes.

Saving model settings resets the client's breaker after any active half-open
trial ends. The trial keeps its exclusive slot until the request finishes or
the stream closes. Its outcome does not affect the reset breaker's counters.
A caller that stops consuming a stream must close it before another trial
can be admitted.
