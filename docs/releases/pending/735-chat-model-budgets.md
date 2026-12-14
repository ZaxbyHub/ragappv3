# Chat context windows and thinking response timing

Chat budgets rendered prompts and answers against the configured model window. Set `OLLAMA_NUM_CTX` to the loaded Thinking model’s context window. This window also applies to Instant chat in unified topology. In split topology, set `LM_STUDIO_CONTEXT_LENGTH` to the Instant model’s loaded window. The estimate includes a framing allowance and can differ from the provider’s tokenizer or chat template.

When a prompt can be reduced, chat leaves room for an answer according to `PROMPT_RESERVE_OUTPUT_TOKENS`, the requested output limit, and the provider window. Protected history and evidence can reduce that allowance. Thinking-mode JSON replies still return one complete response, but read from a provider stream internally. The per-read timeout applies between chunks, and `STREAM_TOTAL_DEADLINE_SECONDS` bounds each stream attempt (default 3600 seconds).
