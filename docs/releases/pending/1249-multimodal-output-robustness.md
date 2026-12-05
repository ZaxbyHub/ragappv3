# Multimodal enrichment and query-time vision tolerate reasoning output; multimodal settings apply live (#1249)

## Summary

Multimodal enrichment no longer fails permanently when the vision model starts its answer with a `<think>`
block, query-time vision no longer feeds model reasoning into the answer prompt, an enrichment task that
fails while saving its result is retried instead of being left `running`, a settings save now changes the
live multimodal client's timeout, concurrency and mode, and shutdown closes the multimodal client.

## Behavior changes

- **Leading reasoning before enrichment JSON is ignored.** `parse_derived_response` removes one `<think>`
  block (any casing, any attributes) at the very start of the provider response before the existing
  code-fence strip and JSON parse. Such a response is now stored as a description instead of being marked
  `provider_invalid_schema` (`failed_permanent`). Only a leading block is removed: a `<think>` inside a JSON
  string value is kept as data, and reasoning after the JSON still fails the parse. A response that is only
  reasoning (closed, or an unterminated `<think>` that runs to the end) still fails as malformed JSON.
  These leading-reasoning shapes are not recognised and still fail as `provider_invalid_schema`: an orphan
  closer with no opener (`reasoning</think>{...}`), two consecutive leading `<think>` blocks (only the first
  is removed), any text before the block, a code fence that wraps the `<think>` block, and a leading byte
  order mark before the block.
- **Query-time vision observations drop reasoning.** `_validate_observation` runs
  `sanitize_assistant_content` before collapsing whitespace, so `<think>` text never reaches the
  `<visual_observation>` prompt block. A response that is only reasoning counts as `empty_response`. The
  raw response is first cut to `MAX_OBSERVATION_INPUT_CHARS` (64 x the 2000-character observation cap) so
  the sanitizer's cost on the event loop stays bounded.
- **A persist failure after the claim is retried.** If saving the enrichment result (stage completion,
  derived row or commit) raises after the atom's `enrich` stage was claimed, the stage is set to
  `failed_retryable` (`provider_network_failure`), the attempted transmission is audited with outcome
  `failed`, and `enrich_atoms` reports the atom in `retryable`, so the worker schedules its bounded retry.
  Before, the stage stayed `running` until the next process start.
- **Escaped task exceptions are logged and counted.** `enrich_atoms` logs any task exception other than a
  cancellation at WARNING (exception type only) and counts that atom in `retryable`. A cancelled task is
  still not counted.
- **Multimodal settings apply live.** Saving `multimodal_timeout_seconds`, `multimodal_concurrency` or
  `multimodal_mode` through the settings API now reaches `app.state.multimodal_client`, like
  `multimodal_chat_url` and `multimodal_model` already did. A timeout or concurrency change rebuilds the
  client's HTTP connection pool on its next request (the old pool is closed once its in-flight requests
  end); a concurrency change also installs a new request semaphore (requests already running release the
  old one; requests already waiting on the old semaphore stay gated by it until they get in, then run on
  the rebuilt pool, whose limits carry the new concurrency); a mode change updates the `logical_mode`
  reported in the audit provider snapshot.
- **Shutdown closes the multimodal client.** The lifespan shutdown closes `app.state.multimodal_client`
  (stage `multimodal_client close`) after the two LLM clients, under the existing aggregate shutdown
  budget. A closed multimodal client rejects further requests with a retryable
  `provider_network_failure` until it is started again, so a request racing shutdown cannot open a new
  connection pool that is never closed.

## Not changed

- If marking the stage `failed_retryable` after a persist failure itself fails (the database is still
  unwritable), the stage stays `running`: `enrich_atoms` counts the atom retryable, and only startup
  recovery returns the stage to `pending`. No extra retry is added.
- Query-time vision builds a fresh client per request from the live settings, so it needed no rebind.
- Atoms already marked `failed_permanent` with `provider_invalid_schema` before this change are not
  re-enriched automatically; there is no backfill.
- The pooled database connection held across the vision-model call (#1225), range validation of the
  multimodal settings on the environment path (#1245), and the shutdown budget arithmetic.

## Migration

No manual step.
