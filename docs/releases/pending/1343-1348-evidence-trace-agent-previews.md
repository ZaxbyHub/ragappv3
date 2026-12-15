# Evidence traces, supersession, pronoun clarification and agent previews (#1343, #1348)

## #1343 — Evidence trace, supersession and retrieval visibility

### What changed

- **Evidence ledger.** With `RAG_TRACE_IN_RESPONSE=true`, the trace on the chat `done` payload now includes three fields, on both the standard and the agentic path:
  - `evidence`: the ordered passages that survived each retrieval stage, from `search` through `prompt_shed` and `cited`, with per-sub-query child ledgers. For each passage it names the first stage that dropped it, or a gate such as `scope`, `maintenance` or `wiki_gate`.
  - `timings`: `first_progress_ms`, `first_text_ms`, `first_supported_text_ms` and `completion_ms`.
  - `reference`: how a pronoun in the question was classified.

  Default logs carry only stage counts and a reference summary. No query or passage text is logged.
- **Supersession.** New `PUT /api/documents/{file_id}/supersedes` (vault admin, CSRF-protected). It takes the body `{"supersedes_file_id": int | null}` and returns the updated document. `DocumentResponse` gains `supersedes_file_id`, which is populated on `GET /api/documents` and `GET /api/documents/{file_id}`. The document detail page has a **Supersedes** card that shows the link and lets a vault admin set or clear it; once the editor loads the vault's documents it also names the documents that supersede the one shown. The route returns:
  - the same `404` (status and body) for a missing target and for any target in another vault, whether or not the caller can read that vault;
  - `400` when the target is the document itself or would create a cycle;
  - an audit row (`supersedes_set` or `supersedes_clear`) on every change.

  Once the newer document is fully indexed, the older one is hidden from chat, agentic retrieval, MCP retrieval, `POST /api/search` and the evaluation helpers. An explicit `document_ids` selection still retrieves it. While the successor is only partial, the older file stays retrievable and the currency warning remains.
- **Retrieval visibility on every path.** Agentic retrieval, MCP retrieval and `POST /api/search` now apply the chat path's indexed-file filter. Before this change, rows from pending, processing or deleted-but-unpurged files could appear on those paths. `POST /api/search` can therefore return fewer than `limit` results. If the lookup fails, results are returned unfiltered, as on the chat path.
- **Bug fix: agentic `top_k` leak.** The agentic retrieval tool used to write its `top_k` into the shared engine's `retrieval_top_k`. That could change the passage count of concurrent chat requests. The value now applies to the tool's own call only.
- **Pronoun clarification ("ask, never guess").** A he, she, him, her, his or hers question that follows a topic change, with two or more possible people, returns a short clarification question instead of an answer. No search runs for that turn. A detected name is never put into the search on its own: every other question, including one where exactly one person was found, is searched as asked.
  - The question arrives as normal answer content on both chat routes (streaming and non-streaming, standard and agentic). The streaming `done` payload and the non-stream `ChatResponse` carry `clarification: {candidates, pending_question, pending_question_hash}`; it is `null` on every other turn, error `done` frames included. `pending_question_hash` is an HMAC-SHA256 over the asking user, the question and the candidates, keyed from the deployment secret (`JWT_SECRET_KEY`, else `ADMIN_SECRET_TOKEN`), so a marker resumes only for the user it was issued to (their reload or fork included); another user's fork of a shared session does not resume it. The chat UI shows the candidates under the question.
  - The marker is stored on the assistant message, read back in history, copied on fork, and accepted on `ChatMessage`, add-message and batch requests.
  - The marker applies only to the next message, and only when that message is exactly one of the offered names (case and surrounding punctuation ignored). The name is then put into the pending question, which is searched and passed to the answer model. Any other reply ("not Rowan", two names, a new question) is handled as a new question.
  - Not triggered when a determiner, possessive or quantifier plus a noun ("the CEO", "my wife", "every manager"), or "someone", "anyone", "whoever" and similar, comes before the first pronoun, when the question says "he or she", "his/her" or "s/he", or for a "remember ..." memory instruction (which is stored as before). A plural noun right before the pronoun ("the employees she manages") does not block.
  - Short follow-ups that use these pronouns ("What about her limit?") no longer go through the auxiliary follow-up rewrite.
  - The trace `reference` records `unambiguous` (with the person found), `needs_clarification` or `clarification_resolved`, the candidates and the earlier entities; `applied_to_retrieval` is true only when a user-selected name was searched. A clarification never offers a name that another mention marks as a place or system ("the Austin site").
  - Names are recognised by capitalisation. The detector can miss a name or take another capitalised term for one; that changes only whether a clarification is offered and the trace label, never the search.
  - Migration: `chat_messages.clarification` (TEXT, nullable), added by the startup migrations.

### Tests

- `backend/tests/meridian_audit/test_a3.py` (`test_a3_ac01`…`test_a3_ac05`). All fixtures in this file are **synthetic**: a small invented policy/delegation corpus in two vaults, a token-hash embedder, a citing fake LLM and a fake reranker. No production or customer data is used.
- `backend/tests/test_issue1343_pronoun_reference.py`: detector classification, the question-side gate, resume parsing and name rendering. `test_a3_ac04_retrieval_invariant` runs the frozen synthetic probe corpus `backend/tests/fixtures/issue1343_pronoun_corpus.json` through the engine and checks that the text reaching retrieval is the question as asked unless a clarification is resumed with a selected name.
- `backend/tests/test_issue1343_clarification_storage.py`: migration, persistence (including the streaming route's durable turn), history read, fork and batch paths for the clarification marker. `test_a3_ac04_marker_binding` checks that a marker from the non-stream route (saved by batch) or the streaming route's durable turn resumes for the same user after a reload or fork, and not in another user's fork (standard and agentic paths).
- `backend/tests/test_issue1343_supersedes_route.py`: the supersedes route, `supersedes_file_id` on the list and single-document GET, and the shared superseded-set lookup (only an indexed, same-vault successor hides a file).

### Known caveats

- The MCP retrieval fallback used before the engine is initialized does not apply the visibility filter to its pages or to `open`, because there is no engine to read file status from.
- The clarification marker is signed for one user. Rotating `JWT_SECRET_KEY` (or `ADMIN_SECRET_TOKEN` where it keys the marker) ends pending clarifications: the next reply is handled as a new question.

## #1348 — Bounded evidence previews and continuation guidance for agents

### What changed

- **MCP `retrieval` arguments.** `retrieval` still requires `query` and `vault_id`. It now also accepts `max_bytes`, `cursor` and `open`, all optional. Any other key is a `400`, as before; `top_k` is still rejected. This relaxes the exact-key-set rule from #805 to required ⊆ given ⊆ allowed, and `GET /api/mcp/tools` advertises the new properties.
- **Byte budget.** `max_bytes` caps the rendered response body, measured on the bytes actually sent. The default and ceiling is a code constant of 16384 bytes, not a setting. The minimum is the envelope floor: the larger of a worst-case page with one result and an empty preview, and every fixed envelope (stale, not found, over budget, unavailable). It is computed in code and published as the schema `minimum`. A value below the floor or above the ceiling is a `400`. Rows that do not fit move to the next page. Previews, and the bounded fields `filename` and `section`, are clipped by bytes on character boundaries, so a multi-byte character is never split.
- **Breaking change for MCP clients: result rows.** Engine-path rows and the pre-engine fallback's rows now share one new bounded shape (maintainer decision: accept and document). Each row has `source_label`, `id`, `file_id`, `vault_id`, `filename`, `section`, `page_number`, `score`, `score_type`, `revision` (`file_hash`, `chunk_hash8`), `preview` and `preview_clipped`. The earlier `snippet`, `metadata`, `chunk_bbox` and top-level `file_hash` fields are **removed** from MCP rows. Clients should read `preview` instead of `snippet` and `revision.file_hash` instead of `file_hash`; `metadata` and `chunk_bbox` have no MCP replacement (use the document routes). Fallback rows change too: they gain `preview`, `preview_clipped` and `revision` (with `file_hash` `null`), `vault_id` is the requested integer vault id, and `file_id` is a string. `score_type` is `distance`, `rerank`, `fts`, `positional` (a neighbouring passage added by the retrieval window, whose `score` is a 1.0 placeholder) or `null`. The answer-time `file_hash` is stamped the same way as for the agentic retrieval tool. `output` no longer repeats the query.
- **Accounting and guidance.** The result payload gains an additive `metadata` object, which is empty for `wiki_read`. A `success: false` result names its `error` (`match not found`, `retrieval unavailable` or `match exceeds max_bytes`) and may carry an empty `metadata`, so clients check `success` first. A successful result's `metadata` reports:
  - `status`: `complete`, `empty`, `incomplete` (a swallowed search error, a failed lexical arm or a dropped query variant, named in `degraded`), `clipped` or `stale`.
  - `considered`, the rows the search surfaced, and `unique_documents`, the distinct files among them.
  - `eligible`, `offset`, `returned` and `remaining`.
  - `omitted`, a count per reason: `rank_cap`, `token_pack`, `group_dedup`, `rerank_cut`, `threshold`, `visibility`, `supersession` or `budget`.
  - `next_action`: `continue`, `open_match`, `narrow_query`, `restart` or `none`.
  - `cursor` (the next page) and `page_cursor` (this page).

  The counts on every result page (not the `stale` result, which carries no counts) satisfy `considered == offset + returned + remaining + sum(omitted)`. When the search itself failed (`degraded` includes `search_error`), its rows are discarded and `considered` and `unique_documents` are `0`.
- **Continuation.** The cursor is unsigned and opaque, and holds no server state. It carries a hash of the query and vault, the offset, and a digest of the ordered eligible ids plus the effective parameters (result cap, distance threshold, rerank and hybrid status). Each continuation runs the search again. If the digest changed, the result is `stale` with no rows and `next_action: restart`. Source labels are positional over the snapshot, so page 2 continues the S numbering. A cursor issued for another query or vault, one that does not decode, or one whose offset points past the end of its unchanged snapshot (only a forged cursor can) is a `400`. Argument validation, including the cursor's decoding and its query and vault binding, runs before the vault-read check, so such a cursor is a `400` even without read access; only the `stale` and offset checks run after authorization.
- **Opening a match.** `open` takes a chunk id and returns its supporting span, bounded by the budget, with its source label and revision. These equal the values on the search page. The label comes back only when the page's `page_cursor` is passed. The lookup and vault check are shared with `GET /api/search/chunks/{chunk_id}/context`. A missing chunk, a chunk in another vault and a chunk the caller cannot read all return the same `success: false`, `error: "match not found"` result. `open` applies the search page's visibility (maintainer decision): a chunk of a document that is not `indexed` (pending or processing, for example) or is superseded returns that same result, byte for byte. If the visibility lookup fails, nothing is hidden, as on the search page. `GET /api/search/chunks/{chunk_id}/context` is unchanged and does not apply this filter. A fault in the vault-policy check during `open` returns `success: false`, `error: "retrieval unavailable"`, not a `500`.
- No new MCP tool. The allowlist is still exactly `retrieval` and `wiki_read`.

### Tests

- `backend/tests/meridian_audit/test_a8.py` (`test_a8_ac01`…`test_a8_ac03`) drives `POST /api/mcp/tools/call` on the real app, with a real LanceDB store and SQLite `files` rows. All fixtures are **synthetic**: an invented ledger corpus with multi-byte text and a token-hash embedder. The adverse controls cover:
  - a budget that the result exceeds, the floor, and below-floor and above-ceiling `400`s;
  - missing, other-vault and denied `open` calls giving byte-identical bodies;
  - stale snapshots after a same-vault matching ingest and after a parameter change, and not stale after a same-vault non-matching ingest or another vault's ingest;
  - `empty` against `incomplete` from an injected search failure, with the accounting invariant checked on the failed page;
  - a full cursor walk that returns every eligible row exactly once, on the engine path and on the no-engine fallback.

  `test_a8_open_applies_visibility` opens the pending (file 34) and superseded (file 35) chunks and expects bodies byte-identical to a missing chunk, then checks that a failing visibility lookup hides nothing. `test_a8_open_evaluator_fault` expects the `retrieval unavailable` result when the chunk's vault check faults. `test_a8_positional_score_type` checks that a window neighbour keeps `score_type: positional`.

### Known caveats

- Before the engine is initialized, the MCP fallback has no visibility, threshold or file-hash stage. Every row it finds is eligible, nothing is reported as omitted, `revision.file_hash` is `null`, and the result is never `incomplete`.
- The envelope floor assumes chunk ids of at most 128 bytes (the app generates far shorter ones). A longer stored id is still held to the budget. On a page, a row that cannot fit even with an empty preview is skipped and counted under `omitted.budget`, and the cursor moves past it. An `open` of such a chunk that cannot fit even with an empty span returns a fixed `success: false`, `error: "match exceeds max_bytes"` result. Only a caller who can read the chunk gets this result, so it reveals nothing that the identical missing and denied results hide.
- Each continuation and each labelled `open` runs the search again.
