# fix(eval): score faithfulness by claim support

## What changed
`POST /api/eval/heuristic` now reports faithfulness as the ratio of affirmatively supported answer claims to resolvable claims checked. The prior lexical-overlap faithfulness diagnostic and the other four overlap diagnostics remain available under `details.lexical_overlap`, explicitly labeled as lexical overlap.

## Why
Sentence n-gram overlap can reward shared vocabulary without confirming the factual relation or value. Claim-level relation checks provide a more appropriate deterministic support measure while preserving the old metric as a clearly labeled compatibility diagnostic.

## Migration
Consumers comparing `metrics.faithfulness` across releases should account for the semantics change: historical values measured lexical sentence overlap, while new values measure supported claims divided by resolvable claims. No request shape changed; the response includes additive claim-verdict details.

## Known limitations
This is a deterministic lexical verdict layer, not an independent claim-level judge or entailment model. It intentionally fails closed when an affirmative relation cannot be matched and can conservatively mark heavy paraphrases unsupported when their subject/value spans share no content token.
