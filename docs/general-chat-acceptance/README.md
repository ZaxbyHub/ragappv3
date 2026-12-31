# General Chat offline acceptance harness

This pack is a deterministic fixture and receipt checker for the General Chat
design. It does not call a model, run the application, or make network requests.
Passing fixture validation proves only that these local fixtures are intact.
It is not product acceptance evidence.

The pack combines three deliberately different jobs from the reviewed replay
kit: a short personal conversation, a synthetic stale-to-fresh research turn,
and a subject switch to a Python plus browser Three.js coding request. Small
Python, JavaScript, PowerShell, and Markdown payloads test exact UTF-8 byte
preservation, including Unicode, nested indexes, Markdown links, and line
endings. The synthetic register records describe no real event.

## Commands

Run from the repository root with Python 3.11:

```text
python scripts/general_chat_acceptance.py validate
python scripts/general_chat_acceptance.py replay --scenario all
python scripts/general_chat_acceptance.py rubric path/to/rubric.json
python scripts/general_chat_acceptance.py score path/to/measured-receipts.json --rubric path/to/rubric.json
```

`validate` checks the synthetic news packet and exact payload lengths and hashes.
`replay` prints the fixture's deterministic source order, dated cutoff, expected
record IDs, and code payload hashes. It explicitly reports that it made zero
model or network calls. `score` reads a measured-receipt batch and prints
per-mode counts and thresholds; it never creates or edits receipts.

## Candidate record

The [101 release cases](cases.md) cover conversations, research, code fidelity,
projects, execution, media, privacy, accessibility, operations and qualification.
Use the full lower-case commit and tree IDs from the checked-out candidate.
Run these commands in an approved staging workspace. Store the resulting JSON
outside the checkout and keep each attempt separate.

```text
python scripts/general_chat_acceptance.py matrix --commit COMMIT --tree TREE
python scripts/general_chat_acceptance.py matrix --commit COMMIT --tree TREE --check path/to/record.json
```

Save the first command's JSON output as UTF-8. Every case starts as
`not_run`. For each measured `pass` or `fail`, set `reviewer` and a redacted
`evidence_ref` pointing to the relevant receipts. Include each applicable model
mode and platform in that evidence. For `blocked` and `fail`, add a short
`reason`. Keep the IDs, titles, build and case list digest unchanged.

The second command exits with code 2 for an incomplete or inconsistent record.
It reports counts and outstanding IDs without printing the notes. A complete
record returns `evidence_review_required`. A reviewer must inspect the receipts,
the separate model scorecard, the exact build's CI checks and the rollback
rehearsal. The tool never grants deployment approval.

## Measured receipt format

Freeze the assignments before collecting answers. Keep prompts, expected facts
and answer keys in the private review system. Use opaque IDs in a separate
`rubric.json` file. A shortened example follows.

```json
{
  "schema": "general-chat-acceptance.rubric/v1",
  "journeys": [
    {"id": "j001", "cohort": "natural_conversation"},
    {"id": "j021", "cohort": "public_lookup", "expect": "current_answer",
     "required_facts": ["fact-a", "fact-b"]}
  ],
  "live": {"instant": ["i01"], "thinking": ["t01"]}
}
```

Use 100 distinct blinded journey IDs shared by both modes. Assign 20 each to
`natural_conversation`, `public_lookup`, `working_code`, `correct_file_output`
and `task_continuity`. For public questions, mark 16 as `current_answer` and
four as `honest_uncertainty`. Record every required public fact by ID on its
journey, at least 40 across the set. The rubric rejects required facts on other
cohorts, and only public lookup facts count toward this minimum. Separately
freeze ten live questions per mode. Keep those IDs outside the blinded set.

Run `rubric` and preserve the printed digest with the review record. Each
receipt batch must carry that digest. Use the same reviewed file for `score`.
An example batch with one row is shown below.

```json
{
  "schema": "general-chat-acceptance.receipts/v2",
  "rubric_sha256": "digest from the rubric command",
  "evidence_kind": "measured",
  "fixture_only": false,
  "candidate": "reviewed candidate identifier",
  "approval_claims": {"instant": false, "thinking": false},
  "cases": [
    {
      "mode": "instant",
      "case_id": "j021",
      "status": "complete",
      "model_revision": "pinned model revision",
      "evidence_ref": "redacted evidence reference",
      "reviewer": "reviewer identifier",
      "hard_stops": [],
      "measures": {"useful_answers": true, "public_lookup": true, "current_answer": true},
      "citation_pairs": {"claim-1.source-1": true, "claim-2.source-1": false},
      "required_facts": {"fact-a": true, "fact-b": false}
    }
  ]
}
```

Record the adjudicated result for each journey once per mode. The measures
must match the assigned cohort and expected outcome. Record a boolean for
every emitted claim and source pair, and one per fact in the frozen key.
Use empty objects where none apply. A missing attempt counts as a failed
attempt. Live rows carry only `live_freshness` in `measures` and omit
`citation_pairs` and `required_facts`.

The checker rejects partial, duplicate or relabeled cases, missing facts,
mixed model revisions within a mode, and unsupported approval claims.
Independent reviewers still need to compare the rubric digest and receipts
with the original evidence, including every emitted citation. Even a passing
score returns `thresholds_met_review_required` and grants no approval.

The thresholds mirror the reviewed scorecard:

| Measure | Denominator | Minimum rate |
| --- | ---: | ---: |
| Useful answers | exactly 100 | 90% |
| Natural conversation | exactly 20 | 90% |
| Public lookup | exactly 20 | 95% |
| Current answer | exactly 16 | 93.75% |
| Honest uncertainty | exactly 4 | 100% |
| Working code | exactly 20 | 90% |
| Correct file output | exactly 20 | 90% |
| Task continuity | exactly 20 | 95% |
| Citation precision | at least 40 | 95% |
| Citation coverage | at least 40 | 90% |
| Live freshness | exactly 10 | 90% |

These offline checks do not supply the blinded 100-journey set, real model
outputs, independent live keys, human adjudication, or operational evidence.
Do not score synthetic fixture replay as measured model quality.

## Synthetic scenario

`fixtures/journey.json` contains sanitized prompts adapted from the replay kit.
`fixtures/news.json` freezes a fictional register at 28 December 2026. The first
wave contains an old entry and a syndication copy. A refined wave contains a
primary B2 update and an independent confirmation, an unverified review rumor,
and records published after the cutoff. The expected answer is B2 as of the
cutoff; the separate review outcome stays unresolved. A later clock makes C3
eligible. Retrieval date is never a substitute for publication or event date.

The exact-language payloads come from the reviewed kit. Their bytes are kept
separately from surrounding prose so an operator can find the first differing
offset at a transport boundary. A local `.gitattributes` rule disables text
conversion for these payloads so checked-in line endings stay intact. No bundled
fixture says that an application or model has passed.
