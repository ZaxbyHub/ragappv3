# Evidence traces, supersession and pronoun clarification (#1343)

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
  - The question arrives as normal answer content on both chat routes (streaming and non-streaming, standard and agentic). The streaming `done` payload and the non-stream `ChatResponse` carry `clarification: {candidates, pending_question, pending_question_hash}`; it is `null` on every other turn. The chat UI shows the candidates under the question.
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
- `backend/tests/test_issue1343_clarification_storage.py`: migration, persistence (including the streaming route's durable turn), history read, fork and batch paths for the clarification marker.
- `backend/tests/test_issue1343_supersedes_route.py`: the supersedes route, `supersedes_file_id` on the list and single-document GET, and the shared superseded-set lookup (only an indexed, same-vault successor hides a file).

### Known caveats

- The MCP retrieval fallback used before the engine is initialized does not apply the visibility filter, because there is no engine to read file status from.
- The clarification marker's hash is a consistency check, not a signature. A client that edits its own history can at most change its own retrieval query.
