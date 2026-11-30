# Reject unsafe settings values and start degraded on a bad embedding endpoint (#1245)

## Summary

An admin can no longer save a settings value the process cannot run with, and the
backend no longer crash-loops when the embedding endpoint is unusable at boot. An
empty embedding URL, an unknown vector metric, an invalid reranker model name, and an
embedding batch budget below the probe shape are now rejected when saved. Rows saved
before this release that would break startup are skipped on replay. An embedding
endpoint that fails the startup check now starts the app in a degraded, not-ready state
instead of aborting startup.

## Behavior changes

- **Boot-time rejections (environment / `.env`).** Startup now fails validation for:
  - `VECTOR_METRIC` outside `cosine`, `l2` or `dot`. The legacy aliases `euclidean`
    (→ `l2`) and `dot_product` (→ `dot`) still work. Values are case-sensitive:
    `COSINE`, `Cosine` or `L2` now fail validation, although LanceDB accepted them. Before
    this release, an unknown name was accepted and rejected by LanceDB at query time, and
    an upper-case `L2` was accepted but bypassed the `l2`-specific threshold handling in
    retrieval.
  - `RERANKER_MODEL` that is empty or whitespace, longer than 256 characters, or contains
    a control character.
  - `MULTIMODAL_TIMEOUT_SECONDS`, `MULTIMODAL_CONCURRENCY`,
    `MULTIMODAL_MAX_ASSETS_PER_BATCH`, `MULTIMODAL_MAX_ASSET_BYTES`,
    `MULTIMODAL_MAX_TOTAL_PAYLOAD_BYTES`, `MULTIMODAL_MAX_PIXELS` and
    `MULTIMODAL_MAX_ATTEMPTS` that are `<= 0` or non-finite. The settings API already
    rejected these; `MULTIMODAL_CONCURRENCY=0` used to create a zero-permit semaphore
    that stalled every enrichment call.
- **Startup replay skips.** A persisted empty `ollama_embedding_url` is skipped, so the
  environment or default URL stays in effect. A persisted unknown `vector_metric` is
  skipped and the pre-replay metric is kept. Each skip logs a warning naming the field
  but not its value.
- **Degraded start instead of a crash.** When the embedding endpoint fails the startup
  check (empty, malformed, unresolvable, or blocked by the SSRF guard), the backend now
  starts and `/api/healthz` returns 503 with the readiness issue
  `"embedding endpoint misconfigured at startup"`. Embedding requests fail with a clear
  error until the endpoint is fixed. The issue clears without a restart in two ways:
  - after a valid `ollama_embedding_url` is saved, or
  - once the configured URL becomes usable, for example when a compose service that was
    still starting now resolves. While degraded, `/api/healthz` re-checks the URL at most
    once every 30 seconds per worker.
- **SSRF guard: unencodable hostnames are blocked, not crashed on.** A hostname that IDNA
  encoding rejects (an empty label such as `a..b`, or a label over 63 characters) used
  to raise `UnicodeError` out of the SSRF guard. That crashed startup when it was the
  embedding URL and returned a 500 on a settings save. It is now reported as a blocked
  URL: a degraded start at boot, and a 422 on save.
- **Strict TEI model validation.** `STRICT_EMBEDDING_MODEL_CHECK` validation is skipped
  when the app starts degraded. It is not re-run after the endpoint recovers; it runs
  again only at the next restart.
- **New 422s on `PUT` / `POST /api/settings`:**
  - `ollama_embedding_url` empty or whitespace. The chat, instant, editorial and reranker
    URLs still accept `""` to mean "not configured".
  - `reranker_model` empty, longer than 256 characters, or containing a control character.
  - `vector_metric` outside `cosine` / `l2` / `dot` once aliases are mapped. Aliases are
    stored as the canonical name.
  - `embedding_batch_max_chars` below
    `EMBEDDING_PROBE_BATCH_COUNT * EMBEDDING_PROBE_BATCH_CHARS`. Previously the save took
    effect live and was silently reverted on restart. This only matters when the probe
    shape is raised through the environment, because the default probe (4 x 512) is below
    the 4096 minimum.

## Upgrade notes

- Check `.env` / compose for `VECTOR_METRIC`, `RERANKER_MODEL` and the multimodal limits
  listed above. A value that was previously ignored or misbehaved now stops startup with
  a validation error naming the field. `VECTOR_METRIC` must be lower-case; a persisted
  upper-case metric (for example `L2` saved through the old API) is skipped on replay and
  the environment metric applies instead.
- The Settings UI does not yet check the embedding URL in the browser, so clearing that
  field now shows the server's 422 instead of a client-side message.
