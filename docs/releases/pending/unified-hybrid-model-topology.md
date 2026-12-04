# Unified hybrid-model topology, per-lane reasoning controls, and lane-routing fixes

## Summary

Deployers can now serve both chat modes from **one hybrid model** whose reasoning is
switched per request (for example GigaChat 4, which reads
`chat_template_kwargs.reasoning`), or keep the existing **two-model split**. The
choice is a live setting, so the two setups can be compared without a restart.
The no-think control each request carries is now an explicit per-lane setting
instead of a Qwen-only name match, and several pre-existing lane-routing defects
found while wiring this are fixed.

## New operator-visible settings

| Setting | Default | Meaning |
|---|---|---|
| `LLM_TOPOLOGY` | `split` | `unified` serves Instant from the Thinking pair (`OLLAMA_CHAT_URL` + `CHAT_MODEL` + `CHAT_API_KEY`) with reasoning switched off per request; `INSTANT_CHAT_*` and the LM Studio residency fields are not used for Instant. Applies live; admission budgets regroup on restart. |
| `THINKING_REASONING_CONTROL` | `auto` | No-think template control for the Thinking model's short calls (titles, planning, distillation, editorial fallback); in `unified` it also governs Instant. `auto` = Qwen / LFM3 → `enable_thinking`, GigaChat → `reasoning`, other families → none. `enable_thinking` / `reasoning` force that key (aliased model ids); `none` never sends one. |
| `INSTANT_REASONING_CONTROL` | `auto` | Same, for the Instant model in `split`. |
| `THINKING_REASONING_EFFORT` | `high` | `reasoning_effort` on Thinking requests (previously hard-coded `high`); empty omits it. |
| `DRAFT_EDITORIAL_REASONING_CONTROL` | `enable_thinking` | Editorial no-think control when an explicit editorial model is set. The default preserves the issue #712 behavior. |

The editorial lane (`DRAFT_EDITORIAL_CHAT_URL` / `_MODEL` / `_ENABLE_THINKING`) and the
residency settings (`OLLAMA_KEEP_ALIVE`, `OLLAMA_NUM_CTX`, `LM_STUDIO_TTL`,
`LM_STUDIO_CONTEXT_LENGTH`) are now also editable under Settings → Models. This reverses
the #571 decision to keep the residency settings env-only: `LM_STUDIO_TTL` and the
editorial fields take effect live, while keep-alive, `num_ctx` and the LM Studio context
length are applied by the startup priming call and take effect on restart (the UI says so).

## Behavior changes

- **LFM3 and GigaChat no-think controls.** Under `auto`, LFM3 models now get
  `{"enable_thinking": false}` and GigaChat models get `{"reasoning": false}` (previously
  only Qwen names got a control and every other family reasoned by default, which starved
  small budgets — e.g. an LFM3 Instant model returned empty content on 120-token rewrites).
- **Editorial fallback uses the Thinking lane's control.** With no editorial model set, the
  editorial stages run on the Thinking model and now send its control (previously always
  `enable_thinking`, which a GigaChat Thinking model ignores). When `auto` recognises no
  family (e.g. an aliased Thinking model), the previous `enable_thinking` default is kept.
- **Draft Room** provider preflight and allowlist checks resolve the Instant endpoint through
  the topology, and the preflight reachability probe re-validates addresses at request time.
- **Short calls switch reasoning off.** Session titles (20 tokens), the query planner,
  query rewrites/HyDE, context-distiller synthesis and the agentic planner pass the client's
  no-think control per call and drop `reasoning_effort`, so a reasoning-on default can no
  longer return empty output on these budgets.
- **Agentic mode honors the selected chat mode.** The agentic path previously always used
  the Thinking model.
- **Instant turns use the Instant admission budget.** The chat routes admitted every turn
  under the Thinking (`chat`) budget, so the Instant budget was never used. In `unified`
  the Instant budget maps onto the shared `llm` key. Trade-off: in `split`, an Instant turn
  that falls back to the Thinking model holds only the Instant budget for that fallback.
- **Cross-lane fallback.** A fallback to the other lane's model is capped at that model's
  own `max_tokens` (a 32768 Thinking budget is no longer sent to a 4096-context Instant
  model), and the stream emits a `mode` event so the message badge and the persisted mode
  name the model that answered. (Streaming turns only; a non-streaming turn still reports
  the requested mode, with `llm_metrics.fallback_from` naming the original endpoint.)
- **Health.** In `unified`, Instant health reports the shared endpoint's probe (no second
  probe against the same server). Editorial health falls back to the Thinking URL like the
  editorial client does, instead of reporting "not configured". A late-activated Thinking
  client is now wired into the legacy deep-health probe, and that probe's throwaway client
  carries the configured API key.
- **Draft Room.** An unconfigured Instant endpoint now degrades to the Thinking client at
  stage time (SPEC §14.2), matching the provenance labels that already claimed it.
- **Ingestion LLM work** (contextual chunking, chunk enrichment) also switches reasoning
  off per call, so `INGESTION_LLM_MODE=thinking` no longer starves on a hybrid model.
- **Wiki curator and multimodal enrichment** send the family no-think control for verified
  families (Qwen / LFM3 / GigaChat).
- **Diagnostics.** A non-streaming call that reasons until `finish_reason=length` with no
  content now logs a warning naming the reasoning-control setting.

## Not changed (verified)

- Background ingestion keeps the `background` admission class: its lease wraps the whole
  ingest job (parsing, embedding, LLM enrichment), not just the LLM calls, so moving it onto
  the Instant budget would let long ingest jobs block Instant chat.
