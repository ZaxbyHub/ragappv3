# Auxiliary model deadlines

Retrieval evaluation and query-transformation helpers already used the Instant model lane when available. This change additionally routes agentic planning and context-distillation synthesis through the auxiliary lane. User-facing answer synthesis still uses the requested chat mode. At startup, the service reports when auxiliary calls fall back to the Thinking model.

`AUXILIARY_REQUEST_TIMEOUT_SECONDS` defaults to 30 seconds. It bounds one auxiliary operation, including the retrieval evaluator retry. The caller uses its existing fallback after the deadline. Deadline expiry is neutral to the auxiliary client's circuit breaker. Provider-reported failures, including outage statuses, connection errors, and HTTP timeouts, still count toward that breaker.

The timeout also applies when auxiliary calls fall back to the Thinking client, where the existing provider timeout is 300 seconds. A hung provider does not trip the breaker through auxiliary deadline expiry, so a Thinking-mode request with several serial auxiliary calls can accumulate latency. At the 30-second default, about six timed-out calls can add roughly three minutes before their caller fallbacks run. Empty completions report the call site, a recognized finish reason, and whether the provider reported reasoning. Prompt and response contents stay out of this diagnostic.
