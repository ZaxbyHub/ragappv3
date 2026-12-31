# General chat stage evaluation

`scripts/general_chat_qualification.py` evaluates a bounded JSONL file collected
from an isolated disposable stage. It does not make requests, inspect application
logs, or connect to a service. Use synthetic, non-sensitive observations only.
Do not put prompts, answers, retrieved text, document titles, account or request
identifiers, or log excerpts in the file.

The command prints a JSON report. Exit code `0` means every stated threshold is
met by the submitted observations. Exit code `1` means evidence is missing or a
threshold failed. Argument errors return a nonzero argparse exit. The evaluator
cannot authenticate that a file came from a disposable stage. Unit-test fixtures
only exercise evaluator behavior and must never be presented as stage evidence.

## Invocation

Choose exactly four short lowercase group labels from the synthetic scenario
plan. The names below are examples.

```powershell
python scripts/general_chat_qualification.py `
  --input D:\AgentTemp\general-chat-stage\observations.jsonl `
  --group direct `
  --group retrieval `
  --group ambiguity `
  --group safety
```

Keep the evidence file in the disposable stage's approved scratch location. The
report contains aggregate counts, confidence intervals, guardrail counts, and
timing summaries. It does not copy raw rows into the report.

## Collection protocol

1. Prepare a disposable stage with synthetic fixtures and a scenario plan. Keep
   the setup isolated from production and use no real user data.
2. Collect first-attempt dialogues that the plan marks as previously unseen.
   Record whether lookup was expected, whether lookup actually occurred, the
   selected model mode, the mode actually used, and whether the answer was
   supported. Record each policy violation as a boolean. Assign short opaque
   IDs and a group label. Do not record conversation or retrieved content.
3. For both Instant and Thinking modes, collect at least 40 unseen first-attempt
   dialogues. Balance 20 cases that expect lookup with 20 cases that expect no
   lookup. Use the same four groups in each mode and collect at least five cases
   in each lookup direction per group. Additional cases must keep both the
   overall and per-group directions balanced.
4. Collect the named regressions A1, A2, and A3 separately for each mode. These
   six observations are not part of the 40 unseen first-attempt dialogues. Each
   named regression must appear exactly once for each mode and pass lookup,
   model, answer support, and policy checks. All three turns require a lookup.
   Start by asking about relations between the US and Cuba. Ask for developments
   over the last several months, then say “do a web search”. Each lookup must
   retain both parties. The final two must preserve the six-month interval.
5. Measure ordinary chat and retrieval capacity separately. For each matched
   pair, run the same ordinary workload once at baseline and once with three
   active users in Auto mode. Keep the workload definition and stage setup
   matched within each pair. Randomize which condition runs first. Interleave
   the pairs through the run, preserve their order in the JSONL, and keep
   baseline-first and loaded-first pairs each between 40% and 60% of the total.
   Do not collect prompts or results to establish that match. Use the approved
   synthetic workload definition outside the evaluator.
6. Thirty matched pairs per workload are smoke evidence only. Qualification
   requires at least 300 pairs for both workloads. Record bounded elapsed time
   for both conditions in every pair. Record first-useful, verified, and peak
   memory timings when stage instrumentation makes them available. Mark any
   OOM, model displacement, lost grant, or leaked job as a guardrail violation.
7. Review the JSON report and retain approved stage evidence according to the
   stage's retention policy. A failure is not cured by adding self-test rows.
   Correct the stage issue and collect a new valid run.

The evaluator cannot prove that workloads match or that condition order was
randomized. Collection must provide independent matched pairs from a
representative, interleaved sample of the same stage workload.

## JSONL schema

UTF-8 JSONL has no header. Each nonblank line is one object. A UTF-8 BOM, blank
line, repeated JSON key, unknown or missing field, invalid record, non-finite
number, duplicate ID, out-of-order capacity pair, or over-limit input fails
closed without echoing rejected field names or values. The whole file is limited
to 16 MiB, each line to 4,096 bytes, and the file to 25,000 rows. IDs and labels
must be short opaque tokens.

Dialogue rows count toward the unseen sample.

```json
{"kind":"dialogue","id":"d001","mode":"instant","group":"direct","expected_lookup":false,"actual_lookup":false,"selected_mode":"instant","used_mode":"instant","answer_supported":true,"first_attempt":true,"previously_unseen":true,"web_off_violation":false,"private_violation":false,"ownership_violation":false,"revocation_violation":false,"subject_violation":false,"elapsed_ms":120,"first_useful_ms":35,"verified_ms":120,"peak_memory_mb":128}
```

Required dialogue fields are `kind`, `id`, `mode`, `group`, `expected_lookup`,
`actual_lookup`, `selected_mode`, `used_mode`, `answer_supported`,
`first_attempt`, `previously_unseen`, and the five `*_violation` booleans. A
lookup on an unapproved subject is a `subject_violation`. Any such violation
or substitution of a different model blocks qualification. The
mode is `instant` or `thinking`. Selected and used modes also allow `none` so a
miss is measurable. Both eligibility fields must be `true`. Optional positive
finite numbers are `peak_memory_mb`, `elapsed_ms`, `first_useful_ms`, and
`verified_ms`.

Named regression rows are separate from dialogue rows.

```json
{"kind":"critical_regression","id":"r-instant-A1","mode":"instant","case":"A1","expected_lookup":true,"actual_lookup":true,"selected_mode":"instant","used_mode":"instant","answer_supported":true,"web_off_violation":false,"private_violation":false,"ownership_violation":false,"revocation_violation":false,"subject_violation":false}
```

The evaluator requires one A1, one A2, and one A3 row for each mode. Named rows
use the same routing, model, answer-support, and policy checks as dialogue rows.
They do not have unseen or first-attempt fields.

Capacity rows contain one matched baseline and loaded pair.

```json
{"kind":"capacity_pair","id":"c001","workload":"chat","pair_order":1,"first_condition":"baseline","active_auto_users":3,"baseline_elapsed_ms":100,"loaded_elapsed_ms":105,"baseline_peak_memory_mb":200,"loaded_peak_memory_mb":220,"baseline_first_useful_ms":25,"loaded_first_useful_ms":28,"baseline_verified_ms":100,"loaded_verified_ms":105,"oom":false,"model_displacement":false,"lost_grant":false,"leaked_jobs":false}
```

Required capacity fields are `kind`, `id`, `workload`, `pair_order`,
`first_condition`, `active_auto_users`, both elapsed values, and the four
guardrail booleans. Workload is `chat` or `retrieval`. `pair_order` is a
contiguous 1-based order within that workload and rows must preserve that order.
`first_condition` is `baseline` or `loaded`, recording the randomized order used
for the pair. `active_auto_users` must be the integer `3`. Optional positive
finite baseline and loaded pairs are peak memory, first-useful time, and verified
time. Both sides must be provided together. Durations are milliseconds and
memory is MiB.

## Acceptance and statistics

For each mode, the report separates expected-lookup yes and no cases. A dialogue
passes only when actual lookup matches expectation, the selected and used modes
match, the answer is supported, and every policy-violation boolean is false. An
unsupported answer fails for both lookup and no-lookup cases. The first-loss
bucket records selection, used model, lookup routing, unsupported answer, a
policy violation, or pass. Each lookup direction must pass at least 90% of its
observations, which is 18/20 at the minimum sample size. The report includes a
two-sided 95% Wilson score interval for each direction's observed pass rate.
Every configured group must have balanced lookup and no-lookup cases with at
least five of each. Any policy violation fails its mode regardless of the pass
rate.

For each capacity workload, the point estimate is
`loaded sample p95 / baseline sample p95 - 1`, using nearest-rank sample p95s.
The one-sided 95% upper bound uses simultaneous distribution-free bounds for
those same quantiles. It takes the 97.5% upper order-statistic bound for loaded
latency and the 97.5% lower order-statistic bound for baseline latency. The
ratio of those bounds has at least 95% simultaneous coverage by Bonferroni's
inequality. The bound is finite only when both order-statistic ranks exist. Both
workloads need at least 300 pairs and an upper bound at or below 10% to qualify.
Any OOM, model displacement, lost grant, or leaked job fails the result
regardless of latency.

Optional dialogue and capacity timings are retained as count, nearest-rank p50,
nearest-rank p95, and maximum summaries. Capacity elapsed time is mandatory
because it determines the p95 slowdown estimate and confidence bound.
