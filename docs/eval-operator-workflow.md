# Evaluation Operator Workflow

How an operator turns a real vault into trustworthy evaluation evidence for
the deterministic harness (issue #237). The deterministic harness itself
runs in CI with synthetic fixtures; **operator data gates real-quality
conclusions** — no fabricated gold, no green empty benchmark.

## 1. Label representative real-corpus questions

1. Pick 20–50 questions a real user actually asked (or would ask) of the
   vault, spanning document retrieval, memory, wiki and no-match paths.
   (F2 expands this labeled pool to at least 50 cases.)
2. For each question, record the ground truth:
   - the file ids / chunk uids that should be retrieved
     (`expected_chunk_ids` / `expected_source_labels`),
   - optional memory / wiki / artifact expectations,
   - an optional reference answer (`expected_facts` — short, checkable
     facts, not prose),
   - `expect_no_match` for questions the system must answer with "no match".
3. Add each labeled case to a golden JSONL dataset using the versioned
   schema (`tests.eval.golden_schema.dump_cases`); the loader rejects
   duplicate ids and unknown schema versions.
4. Quality over quantity: every wrong label poisons every metric computed
   from it. Have a second person spot-check 10% of the labels.

## 2. Keep tuning and held-out apart

Assign every case id to exactly one split in a dataset manifest
(`fixtures/dataset_manifest.json` shape: `tuning_case_ids`,
`held_out_case_ids`). The loader enforces disjointness, non-emptiness and
that every manifest id exists — run experiments and any threshold tuning
against the **tuning** split only, and report final numbers from the
**held-out** split. Reusing held-out cases for tuning silently converts
your evaluation into a fitted score.

## 3. Run the deterministic harness

```
cd backend
python -m tests.eval.run_eval \
  --golden tests/eval/fixtures/golden.jsonl \
  --results <your results JSONL> \
  --manifest tests/eval/fixtures/dataset_manifest.json \
  --out report.json
```

The report states actual sample counts, per-metric denominators
(`metric_n`, `metric_skipped`), deterministic uncertainty intervals
(`uncertainty`, method `normal_approx_95_clamped`) and metric definitions.
The `/api/eval/heuristic` faithfulness value is a claim-support ratio; its
separate `details.lexical_overlap` values remain lexical-overlap diagnostics.
Both are deterministic sanity checks, not calibrated or reference-based truth.

## 3a. The deterministic retrieval gold corpus (issue #658)

`backend/tests/fixtures/retrieval_gold/` ships a sha-pinned synthetic corpus
(10 plain-text documents on deliberately confusable topics: a superseded
specification revision pair sharing a verbatim preamble, a competing vendor
specification, a distributor bulletin contradicting the controlling spec,
and a memo quoting it) with 25 pinned query/expected-span cases, enforced by
`backend/tests/test_retrieval_gold_corpus.py` in the Backend CI job (~8s,
fully offline). Manifest hashes are computed over CRLF-to-LF normalized
bytes, so the corpus holds identically on Linux CI and Windows/CRLF
checkouts.

What the retrieval gold corpus PROVES, deterministically in CI: retrieval
discrimination on confusable fixtures — every expected passage ranks in the
top-k of the real LanceDB dense + BM25 hybrid search with real RRF fusion,
and the expected document survives the real production relevance cutoff
(per-document dedup may keep a different chunk of that document); near-trap
passages from the wrong document never outrank the expected passage; and an
out-of-domain query returns no confident hit instead of a hallucinated one.

What it does NOT prove: answer quality or generation faithfulness (still
requires the labeled real corpus in section 1 and the human calibration
panel in section 5); calibrated relevance bands (issue #36 calibration
remains the source); real-embedding semantics — the harness substitutes a
deterministic token-hash embedding for the network-bound embedding provider,
so synonym/paraphrase retrieval is out of reach by construction (the
`morphological_variant` cases cover only token-sharing variants); the real
`SemanticChunker` (the harness splits fixtures by its documented paragraph
policy at the 768/1536 scales instead); reranker integration (pinned off);
and multi-variant query transformation (pinned off). A ranking regression
caught here is real; absence of a regression here is not evidence about the
substituted components.

## 4. Compare runs before/after a change

`app.services.eval_compare.compare_runs` loads two run reports (each
stamped with code/model/config/corpus hashes via
`environment_fingerprint`) and returns per-metric deltas over matched
resources with intervals carried through. Identical runs compare to a zero
delta; a retrieval-affecting change (chunking, fusion weights, reranker,
embedding model) must show its delta on the affected metrics — and nothing
else moved.

What to feed `compare_runs` (issue #718): every `/api/eval/live` run is
persisted TWICE under `data/eval-runs/` — the append-only audit log
`runs.jsonl` (one JSON line per run) and a per-run single-object report
`runs-<run_id>.json` carrying the `environment`/`metrics` envelope
`load_run_report` requires. Load each per-run report with
`load_run_report(path)`, then pass the returned `RunReport` objects to
`compare_runs(baseline, candidate)` (it takes objects, not paths).
`runs.jsonl` is the audit log (`load_run_report` parses a whole file as
one JSON object, so a multi-run JSONL file is not a valid input). Commit
both artifacts per experiment so downstream consumers (F2 / #36) can
re-derive comparisons.

The eval POST routes (`/api/eval/live`, `/api/eval/heuristic` and the
`/api/eval/ragas` alias) are CSRF-protected (issue #1296): a scripted
client must send the CSRF cookie from `GET /api/csrf-token` together with
the same value as the `X-CSRF-Token` header, even with a bearer token. See
the reindex curl example in `README.md`.

Live runs record the requested `top_k`, each query's `effective_top_k`,
and `metric_version` in the response and stored reports. Effective depth
counts the returned rank slots within the cutoff. The current engine
includes unidentified file slots. Legacy adapters can report only the
IDs they return. Depth is zero for an empty result and null for an
unavailable retrieval. Starting with `file-rank-v2`, repeated file IDs
earn gain once, and only unique judgments contribute to the ideal
ranking at the requested cutoff. A short result keeps the same ideal
ranking. The offline runner also records the scorer version in its
`run_report` envelope. Compare runs with matching metric versions.
Rerun an older baseline before comparing it with a versioned result.

## 5. Optional: live judge evaluation (never in CI)

`app.services.eval_judge.JudgeAdapter` scores candidate answers through a
caller-injected judge client. Every judgment records the judge identity
(provider/model/prompt version), bias controls (seeded position
randomization, optional cross-family judge) and human-calibration
metadata. Calibrate against a human-labeled panel before trusting judge
scores, and keep judges out of deterministic CI entirely.

## 6. User reports as evaluation cases

Users report quality problems from the chat UI (`incorrect_answer`,
`missing_source`, `stale_source`, `bad_extraction`), bound to the exact
message identity and provenance. Operators convert a report
(`POST /api/quality/reports/{id}/convert`) into a replayable evaluation
case with an expected outcome, then compare before/after replays
(`POST /api/quality/eval-cases/{id}/compare`) — a reported failure must be
replayable against the same inputs and comparable after the fix.

If the referenced message, session or report is deleted between the handler's
lookup and its write, the report endpoints answer the route's documented 404
(`Session not found`, `Message not found in this session`, or `Quality report
not found`) rather than mapping the constraint failure to the duplicate-submit
winner or returning HTTP 500. A retry of the same `(message_id, category)`
identity still returns the canonical row. A differing note from a second
authorized user is folded into the canonical note with the repo's ` || `
convention and the submitter id; an identical retry is a no-op.

## Trace-based evaluation (E09, deferred)

Evaluating over OTLP traces (question, retrieved contexts, answer captured
per turn) is deferred to issue #518, which owns the OTel telemetry carrier.
Retention/privacy decision: trace payloads must carry identifiers and
counts only until #518 lands — `rag_trace.py` logs identifiers/counts, not
query text or context bodies; extending trace payloads to full evaluation
inputs is a deliberate retention decision that #518 must make explicitly,
not a side effect of this evaluator.
