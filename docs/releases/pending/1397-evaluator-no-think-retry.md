# fix(evaluator): retry rejected no-think controls

## What changed
The retrieval evaluator now retries a provider's HTTP 400 or 422 response to its no-think control once without either reasoning control. The retry shares the original deadline and uses a distinct auxiliary-call label. Failures of this compatibility retry have dedicated telemetry reasons. Evaluator fail-open accounting now uses the telemetry counter family only.

## Why
Some compatible providers reject `reasoning_effort="none"` as an unsupported enum value. Previously that validation response failed retrieval evaluation open, even though the provider could still return a classification without the optional control.

## Migration
No configuration or API migration is required. The `/metrics` evaluator fail-open reason vocabulary now includes `no_think_retry_exception`, `no_think_retry_empty`, and `no_think_retry_unexpected`. The legacy write-only `RetrievalEvaluator.fail_open_count` attribute is removed; operators should use the telemetry metric.

## Known limitations
A 400/422 response for a reason unrelated to enum validation is optimistically treated as a rejected control and receives one control-free retry. Providers rejecting both forms still fail open, with the retry-specific cause counted. Budget exhaustion (an empty primary response) keeps the historical widened-budget retry and never engages the control-free arm; an HTTP 4xx on that widened arm still fail-opens under the generic `exception` reason (the compatibility arm repairs only the primary call's rejected control). The lexical verdict layer associated with issue #1341 is conservative: heavy relation paraphrases whose subject/value spans share no content token remain unsupported rather than being inferred as supported.
