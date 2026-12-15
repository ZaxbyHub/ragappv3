# Source / Score / Citation Wire Schema

Authoritative contract for the evidence metadata serialized by the chat
pipeline (stream SSE done payload and non-stream response). Consumed by the
frontend chat components and by downstream workstreams (roadmap #510 B1;
consumers A1/A2/F1). All additions described here are additive and optional —
previously stored messages deserialize unchanged.

## Source identity (`sources[].id`)

The `id` on every serialized source card is the **actual LanceDB record id**,
resolved through the exact-ID preview lookup (`GET /search/chunks/{id}/context`
→ `get_chunks_by_uid`, exact match only):

- Current format (reupload-safe, default since `reupload_safe_order=True`):
  `{file_id}_{hash8}_{scale}_{index}` e.g. `42_ab12cd34_default_0`.
- Legacy format: `{file_id}_{scale}_{index}` or `{file_id}_{index}`.

Rules:

- A legacy id is **never reconstructed** for a content-hash record. If a
  record stores a hashed id, that exact id is what reaches the chat payload
  and what the preview endpoint must resolve.
- Window expansion preserves identity: the center passage appears exactly
  once; the expanded (adjacent) sources carry their own stored record ids.
- Two distinct artifacts with identical text remain distinct sources
  (identity is file-scoped / artifact-scoped, not text-scoped).

## Source labels (`source_label`)

`S1, S2, …` are **stable positional labels** assigned over the serialized
source list. Wiki evidence uses `W#`, KMS `K#`, memories `M#`.

- Agentic retrieval labels extend **one global sequence** across rounds: round
  2's first source is `S{n+1}`, matching the synthesis prompt, inline
  citations, and source cards (no duplicate `S1`).

## Scores (`score`, `score_type`)

`score_type` tells the consumer how to interpret each source's `score`:

| value | meaning | polarity |
|---|---|---|
| `distance` | vector distance (cosine or L2 per `vector_metric`) | lower = better |
| `rerank` | reranker relevance score | higher = better |
| `rrf` | reciprocal-rank fusion score (hybrid) | higher = better |
| `fts` | per-source override: raw LanceDB/tantivy BM25 `_score` on an FTS-only hit (issue #1070) | higher = better (BM25 magnitude — uncalibrated against the distance/rerank thresholds; consumers suppress the relevance label instead of banding it) |

**Per-source override:** the payload-level `score_type` types the pipeline
(`distance`/`rerank`). An individual `sources[]` entry may carry its OWN
`score_type` (currently only `"fts"`, emitted by
`DocumentRetrievalService.to_source_metadata` when the source's score came
from the FTS `_score` tier): a per-source value, when present, describes
that entry's `score` and takes precedence over the payload-level value for
that entry. Consumers that band scores by payload-level semantics must
null-guard the label for `fts` (it has no calibrated band) rather than
reusing the payload-level polarity — see the frontend
`getRelevanceLabel` contract (relevance.ts), which returns `null` for it.
A source WITHOUT a per-source `score_type` keeps the payload-level
interpretation unchanged (older payloads deserialize identically — the
field is additive and optional).

`vector_metric` (default `cosine`) is applied explicitly on **every** dense
query — flat scans as well as ANN — so distance semantics agree with the ANN
index configuration.

## Answer contract (`answer_contract`)

```json
{
  "answer": "…",
  "citations": [{"label": "S1", "evidence_type": "document|memory|wiki|kms|image|chart|table|equation|code"}],
  "abstained": false,
  "abstention_basis": "decision" | "unavailable"
}
```

`abstained` reflects an **explicit decision** (`abstention_basis =
"decision"`): the pipeline decided the answer abstained (no citations and no
citable evidence) or answered from evidence (any citation). When no decision
is available (legacy prose), `abstention_basis = "unavailable"` and
`abstained` carries no meaning — it is never guessed from the answer text
(a factual answer quoting "don't know" is not abstaining).

## Honesty fields (PRODUCT-ENH-04)

Retrieval relevance (`score`/`score_type`), textual support
(`citation_confidence`, `unverifiable_claims`), and source freshness
(`currency_warnings`) are separate, never conflated:

- `currency_warnings: string[]` — supersession/currency advisories (a
  retrieved document may have a newer version in the vault). Surfaced in the
  done payload on **both** stream and non-stream paths.
- `citation_confidence` — per-label citation support scores from the engine's
  citation validator (`Dict[str, float]`, e.g. `{"S1": 0.9}`). Since issue
  #714 the dict spans every cited label family: `[S#]` document scores plus
  `[M#]`/`[W#]`/`[K#]` scores computed against the evidence body the prompt
  rendered (memory `content`, wiki `claim_text or excerpt`, KMS
  `excerpt or summary`). Key presence is registry-gated: a label scores only
  when it was cited AND its evidence was offered, so a cited `[W3]` with no
  offered W3 evidence has no key at all (a zero overlap, by contrast, scores
  `0.0`). Surfaced on **both** stream and non-stream paths (issue #688
  completed the non-stream parity; the response field is pass-typed — the
  engine's payload shape is the contract).
- `unverifiable_claims: string[]` — answer sentences the engine could not tie
  to any citation. Surfaced on **both** stream and non-stream paths (issue
  #688).
- Lexical overlap scores are support measurements, not probabilities of
  correctness.

## Published article context (`published_kms_in_context`)

The streaming `done` payload and non-stream chat response can report whether
at least one published knowledge-base article reached the final model context
after prompt trimming. This field describes context availability. Citation
fields describe whether the answer cited that evidence.

| Value | Meaning |
| --- | --- |
| `true` | At least one published article was present in the final context. |
| `false` | Context capture succeeded and contained no published article. |
| `null` or absent | Context capture was unavailable, or the response came from an older server. |

Completed server-owned durable turns retain the signal in session history and
forks. Older, interrupted, and client-saved messages without server-recorded
context may have an unknown value. The client cannot set the flag through
chat message writes.

## Citation enforcement (`citation_enforcement`)

Present when the request's `citation_mode` is `"required"`:

```json
{"mode": "required", "status": "satisfied" | "missing_citations", "detail": "…"}
```

`missing_citations` means the answer's citation labels did not resolve
against what was actually offered, while citable evidence (documents,
memories, wiki, or KMS entries) existed: either no valid citation label was
found, or the answer cited labels that were never offered (phantom labels,
named in `detail`). The response is flagged, never silently returned as an
ordinary uncited answer. With zero citable evidence offered, the status is
`satisfied` (there is nothing citations could be required against).

## Pronoun clarification (`clarification`, issue #1343)

Present on both the stream done payload and the non-stream `ChatResponse`;
`null` on every turn that is not a clarification, the error `done` frames
included. On a clarification turn (`answer_source_mode: "clarification"`
in the trace) it is:

```json
{"candidates": ["Avery Chen", "Rowan"], "pending_question": "…", "pending_question_hash": "<64 hex>"}
```

- `candidates`: at most 5 names, each at most 100 characters;
  `pending_question`: at most 2000 characters (the same bounds validate an
  echoed marker).
- `pending_question_hash` is the server's HMAC-SHA256 over the asking user,
  the pending question and the candidates. A client cannot mint one, and a
  marker issued to one user never resumes for another.
- The marker is stored on the assistant message (`chat_messages.clarification`)
  and returned by history reads and forks. A client echoes it on the last
  history item only (`messages[].clarification` / `history[].clarification`);
  it applies when the next user message is exactly one of the candidates.

## Request controls

On `POST /chat` and `POST /chat/stream` (all optional; defaults preserve
previous behavior):

- `temperature: number|null` — forwarded verbatim to the provider for both
  streaming and non-streaming generation; omitted keeps the provider default.
- `retrieval_mode: "auto" | "semantic" | "keyword"` — `semantic` = dense-only
  retrieval; `keyword` = pure lexical (BM25) retrieval; `auto` = configured
  hybrid. Unknown values are rejected (422). NOTE: these fields previously
  accepted arbitrary strings and ignored them; they are now Literal-validated,
  so a caller passing an unsupported value (e.g. `"hybrid"`) gets a 422
  instead of silent no-op behavior.
- `citation_mode: "enabled" | "disabled" | "required"` — `disabled` strips the
  citation instruction block when present and appends an explicit
  no-citations directive (so the mode takes effect on any prompt chain,
  including stored custom overrides); `required` strengthens it and
  enables the `citation_enforcement` field. Unknown values are rejected (422)
  (same Literal tightening as above). Both controls apply on the standard
  pipeline AND the agentic path (`agentic_rag_enabled=True`): the agentic
  synthesis prompt honors `citation_mode`, and the agentic done payload
  carries `citation_enforcement` / `currency_warnings` with the same
  semantics.
- `metadata_filter` — typed, documented subset; **unknown fields are
  rejected (422), never silently ignored**:

```json
{
  "date_from": "2026-01-01",   // files.document_date >= date_from
  "date_to": "2026-02-01",     // files.document_date <= date_to
  "tags": ["ops", "launch"],   // vault-scoped document tag assignment (document_tags × tags)
  "author": "alice@example.com" // files.email_sender (recorded for email-sourced documents)
}
```

Semantics:

- Resolution is **vault-scoped**; the resolved file-id set never crosses
  vault boundaries.
- Files with no recorded `document_date` are excluded while a date filter is
  active (an unknown date cannot satisfy a range).
- `author` matches the persisted sender of email-sourced documents — the only
  author-like field the vault records today; documents without one simply do
  not match.
- **Zero matches are real results**: when no file satisfies the filter (or
  the metadata tables are unavailable), retrieval applies a zero-match filter
  and returns no sources — a filter is never silently dropped.
- The filter applies with parity across retrieval paths: single, fused
  multi-sub-query, and agentic retrieval.
- Retrieval-only mode (`retrieval_mode` keyword with an empty query text)
  degrades gracefully to dense retrieval and logs at debug; chat always
  supplies the user's message as the lexical query.

## Versioning

This schema evolves additively: new fields are optional, old stored messages
deserialize unchanged, and feature-off defaults reproduce the previous
ranking and response shapes exactly.
