# Draft Room retrieval-stage egress now requires allowlisted origins (#1443)

Issue: #1443 (Draft Room research retrieval sent manuscript-derived text to the
query-rewrite LLM, embedding service and remote reranker without consulting the
origin allowlist; PR #1451 closes it).

## What changed

- The retrieval seam (research-stage retrieval and the fact-stage claim-audit
  retrieval) authorizes every retrieval-stage destination — aux LLM, embedding
  service (including the serving-generation identity origin), and a configured
  remote reranker — against the same `DRAFT_ALLOWED_MODEL_ORIGINS` /
  `DRAFT_SENSITIVE_ALLOWED_MODEL_ORIGINS` policy that already gated the
  compile's chat model calls. Denials settle the compile with
  `provider_origin_not_allowed` before any text leaves.
- The embedding destination is captured once at gate time and pinned for the
  whole retrieval, and every embed POST re-authorizes the pinned URL, so a
  mid-retrieval settings change can no longer move the destination (TOCTOU).
- A mid-operation allowlist revocation now settles the compile with the
  provider-policy error instead of degrading to partial results, and a
  non-policy failure on one query-embedding variant no longer masks a policy
  denial on another variant.

## Operator impact

- Operators whose allowlist lacks the embedding, reranker or aux origin will
  now see every Draft Room compile fail with `provider_origin_not_allowed`
  until the missing origin is added. This is the documented intent of the
  allowlist; the retrieval stage previously bypassed it.
- The aux LLM origin is checked on every retrieval-seam invocation even when
  query transformation is disabled.
- An embedding service that cannot resolve its destination (unconfigured, or a
  capture-side failure) fails the compile with `retrieval_unavailable` rather
  than `research_blocked`.
- `docs/draft-room.md` documents the new retrieval-stage gating and these
  behaviors.
