"""Fact provenance and disposition edge cases for issue #1403."""

import json
from dataclasses import replace

from app.services.draft_prompts import PROMPT_BUNDLE_VERSION
from app.services.draft_store import DraftValidationError, sha256_text
from tests.draft_room.test_issue517_facts_acceptance import (
    DOC_SOURCE,
    OWNER_ID,
    FakeModel,
    FakeRetriever,
    Issue517PipelineBase,
    draft_section_json,
    fact_json,
    happy_responses,
)


class TestEditorialFactEdges(Issue517PipelineBase):
    RECOMMENDATION = "The board should immediately abolish the review window."

    async def _compile_claim(self, text, *, proposition=None, **fields):
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=text)],
            fact=[fact_json(proposition=proposition or text, **fields)],
        ))
        await self._run(model=model)
        revision = self._current_revision()
        self.assertIsNotNone(revision, dict(self._job_row()))
        return revision

    def _recommendation_findings(self):
        return [
            row for row in self._findings()
            if row["rule_id"] == "fact.untraceable_recommendation"
        ]

    def _fresh_draft(self):
        self.draft_id, self.input_id = self._make_draft_with_input()
        self.job_id = self._make_compile_job()

    async def test_unanchored_verdicts_are_nonwaivable_and_cannot_be_ready(self):
        from app.api.routes.draft_room import DraftRoomHTTPError, _sync_mark_ready

        for index, (claim_type, status) in enumerate((
            ("factual", "supported"), ("opinion", "opinion"),
        )):
            if index:
                self._fresh_draft()
            with self.subTest(claim_type=claim_type):
                revision = await self._compile_claim(
                    "The review window is 30 days. [S1]",
                    proposition="The review period lasts thirty days",
                    claim_type=claim_type, status=status,
                )
                claim = self.conn.execute(
                    "SELECT id, status, severity, span_start, span_end "
                    "FROM draft_claims WHERE revision_id = ?", (revision["id"],),
                ).fetchone()
                self.assertEqual(claim["status"], "unsupported")
                self.assertEqual(claim["severity"], "blocker")
                self.assertIsNone(claim["span_start"])
                self.assertIsNone(claim["span_end"])
                self.assertEqual(self.conn.execute(
                    "SELECT COUNT(*) FROM draft_claim_sources WHERE claim_id = ?",
                    (claim["id"],),
                ).fetchone()[0], 0)
                finding = next(row for row in self._findings()
                               if row["rule_id"] == "fact.claim_span_unresolved")
                with self.assertRaises(DraftValidationError):
                    self.store.waive_finding(
                        draft_id=self.draft_id, finding_id=finding["id"],
                        resolved_by=OWNER_ID, resolution_note="Accept model verdict",
                        waiver_rule_version=PROMPT_BUNDLE_VERSION,
                    )
                self.assertEqual(revision["fact_status"], "findings")
                lock = self.conn.execute(
                    "SELECT lock_version FROM drafts WHERE id = ?", (self.draft_id,),
                ).fetchone()[0]
                with self.assertRaises(DraftRoomHTTPError) as caught:
                    _sync_mark_ready(
                        self.conn, draft_id=self.draft_id, owner_id=OWNER_ID,
                        revision_id=revision["id"], lock_version=lock,
                        acknowledge_source_only=True,
                    )
                self.assertEqual(caught.exception.code, "non_waivable_blocker")

    async def test_unassigned_action_blocks_both_model_classifications(self):
        for index, (claim_type, status) in enumerate((
            ("opinion", "opinion"), ("factual", "supported"),
        )):
            if index:
                self._fresh_draft()
            await self._compile_claim(
                self.RECOMMENDATION, claim_type=claim_type, status=status,
            )
            self.assertTrue(self._recommendation_findings())
            self.assertTrue(all(row["severity"] == "blocker"
                                for row in self._recommendation_findings()))
            self.assertEqual(self._claims(self._current_revision()["id"])[0]["status"],
                             "unsupported")

    async def test_single_token_actions_are_nonwaivable_and_cannot_be_ready(self):
        from app.api.routes.draft_room import DraftRoomHTTPError, _sync_mark_ready

        cases = [
            (text, text, "empty", "", True)
            for text in ("Increase.", "Stop!", "Fees are high. Increase.")
        ]
        incidental = (
            ("Increase.", "Increase.", "Fees may increase next year."),
            ("Increase.", "Increase.", "The board voted not to increase fees."),
            ("Fees are high. Increase.", "Increase.", "Fees may increase next year."),
            ("Fees are high. Increase.", "Fees are high. Increase.",
             "Fees are high. Increase is expected."),
            ("Now increase.", "Now increase.",
             "Analysts note that now increase is expected."),
            ("Immediately promptly stop!", "Immediately promptly stop!",
             "The memo lists immediately promptly stop as a heading."),
            ("Stop!", "Stop!", "The board voted not to stop repairs."),
            ("Increase.", "Increase.", '"Increase." was a section heading.'),
            ("Increase.", "Increase.", "The board voted not to\nincrease."),
            ("Increase.", "Increase.", "Fees at Acme Inc. increase."),
            ("Increase.", "Increase.", '"Fees" increase.'),
            ("Stop now.", "Stop now.", "The board voted not to stop now."),
            ("Stop now.", "Stop now.", '"Stop now." was a heading.'),
            ("Increase fees.", "Increase fees.", "The board voted not to increase fees."),
            ("Increase fees.", "Increase fees.", '"Increase fees." was a heading.'),
            ("The board voted not to. Increase.", "The board voted not to. Increase.",
             "The board voted not to increase."),
            ("The board voted not to\nIncrease.", "The board voted not to\nIncrease.",
             "The board voted not to increase."),
            ("Do not. Increase fees.", "Do not. Increase fees.",
             "Do not increase fees."),
        )
        for text, proposition, context in incidental:
            for origin in ("brief", "source"):
                cases.append((text, proposition, origin, context, True))
        for text in (
            "Increase.", "Now increase.", "Fees are high. Increase.",
            "Immediately promptly stop!", "\"Fees\" Increase.",
            "Stop now.", "Increase fees.",
        ):
            for origin in ("brief", "source"):
                cases.append((text, text, origin, text, False))
        mixed_quote = '"Stop!" We should increase funding.'
        cases.append((mixed_quote, mixed_quote, "source",
                      "The archive said " + mixed_quote, False))
        classifications = (("opinion", "opinion"), ("factual", "supported"))
        run_index = 0
        for text, proposition, origin, context, expect_blocker in cases:
            labels = classifications if expect_blocker else classifications[:1]
            for claim_type, status in labels:
                if run_index:
                    self._fresh_draft()
                run_index += 1
                with self.subTest(
                    text=text, proposition=proposition, origin=origin,
                    context=context, claim_type=claim_type,
                ):
                    if origin == "brief":
                        brief = json.loads(self.conn.execute(
                            "SELECT brief_json FROM drafts WHERE id = ?",
                            (self.draft_id,),
                        ).fetchone()[0])
                        brief["purpose"] = context
                        self.conn.execute(
                            "UPDATE drafts SET brief_json = ? WHERE id = ?",
                            (json.dumps(brief), self.draft_id),
                        )
                        self.conn.commit()
                    retriever = FakeRetriever(empty=True)
                    if origin == "source":
                        source = replace(
                            DOC_SOURCE, passage=context,
                            content_sha256=sha256_text(context),
                        )
                        retriever = FakeRetriever(sources=(source,))
                    model = FakeModel(happy_responses(
                        draft=[draft_section_json(markdown=text)],
                        fact=[fact_json(
                            proposition=proposition, claim_type=claim_type, status=status,
                        )],
                    ))
                    await self._run(model=model, retriever=retriever)
                    revision = self._current_revision()
                    self.assertIsNotNone(revision, dict(self._job_row()))
                    findings = self._recommendation_findings()
                    if not expect_blocker:
                        self.assertEqual(findings, [])
                        continue
                    self.assertEqual(len(findings), 1)
                    finding = self.conn.execute(
                        "SELECT id, severity, waivable FROM draft_findings WHERE id = ?",
                        (findings[0]["id"],),
                    ).fetchone()
                    self.assertIsNotNone(finding)
                    self.assertEqual(finding["severity"], "blocker")
                    self.assertEqual(finding["waivable"], 0)
                    self.assertEqual(self._claims(revision["id"])[0]["status"],
                                     "unsupported")
                    with self.assertRaisesRegex(DraftValidationError, "not waivable"):
                        self.store.waive_finding(
                            draft_id=self.draft_id, finding_id=finding["id"],
                            resolved_by=OWNER_ID, resolution_note="Reviewed directive",
                            waiver_rule_version=PROMPT_BUNDLE_VERSION,
                        )
                    lock = self.conn.execute(
                        "SELECT lock_version FROM drafts WHERE id = ?",
                        (self.draft_id,),
                    ).fetchone()[0]
                    with self.assertRaises(DraftRoomHTTPError) as caught:
                        _sync_mark_ready(
                            self.conn, draft_id=self.draft_id, owner_id=OWNER_ID,
                            revision_id=revision["id"], lock_version=lock,
                            acknowledge_source_only=True,
                        )
                    self.assertEqual(caught.exception.code, "non_waivable_blocker")

    async def test_quoted_single_token_actions_keep_opinion_classification(self):
        for index, text in enumerate(('"Increase."', '"Stop!"')):
            if index:
                self._fresh_draft()
            with self.subTest(text=text):
                model = FakeModel(happy_responses(
                    draft=[draft_section_json(markdown=text)],
                    fact=[fact_json(
                        proposition=text, claim_type="opinion", status="opinion",
                    )],
                ))
                await self._run(model=model, retriever=FakeRetriever(empty=True))
                revision = self._current_revision()
                self.assertIsNotNone(revision, dict(self._job_row()))
                self.assertEqual(self._recommendation_findings(), [])
                self.assertEqual(self._claims(revision["id"])[0]["status"], "opinion")

    async def test_unassigned_action_blocker_cannot_be_waived_or_marked_ready(self):
        from app.api.routes.draft_room import DraftRoomHTTPError, _sync_mark_ready

        revision = await self._compile_claim(
            self.RECOMMENDATION, claim_type="opinion", status="opinion",
        )
        findings = self._recommendation_findings()
        self.assertEqual(len(findings), 1)
        finding = self.conn.execute(
            "SELECT id, severity, waivable FROM draft_findings "
            "WHERE revision_id = ? AND rule_id = 'fact.untraceable_recommendation'",
            (revision["id"],),
        ).fetchone()
        self.assertIsNotNone(finding)
        self.assertEqual(finding["severity"], "blocker")
        self.assertEqual(finding["waivable"], 0)
        with self.assertRaisesRegex(DraftValidationError, "not waivable"):
            self.store.waive_finding(
                draft_id=self.draft_id,
                finding_id=finding["id"],
                resolved_by=OWNER_ID,
                resolution_note="Reviewed the recommendation provenance",
                waiver_rule_version=PROMPT_BUNDLE_VERSION,
            )

        lock_version = self.conn.execute(
            "SELECT lock_version FROM drafts WHERE id = ?", (self.draft_id,),
        ).fetchone()[0]
        with self.assertRaises(DraftRoomHTTPError) as caught:
            _sync_mark_ready(
                self.conn,
                draft_id=self.draft_id,
                owner_id=OWNER_ID,
                revision_id=revision["id"],
                lock_version=lock_version,
                acknowledge_source_only=True,
            )
        self.assertEqual(caught.exception.code, "non_waivable_blocker")

        # Controlled positive boundary: change only this fixture row after
        # proving that the real recommendation blocker cannot be waived.
        self.conn.execute(
            "UPDATE draft_findings SET waivable = 1 WHERE id = ?",
            (finding["id"],),
        )
        self.conn.commit()
        self.store.waive_finding(
            draft_id=self.draft_id,
            finding_id=finding["id"],
            resolved_by=OWNER_ID,
            resolution_note="Controlled test-only waivable boundary",
            waiver_rule_version=PROMPT_BUNDLE_VERSION,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM draft_findings WHERE id = ?", (finding["id"],),
            ).fetchone()[0],
            "waived",
        )

    async def test_unanchored_adverse_verdicts_keep_their_distinctions(self):
        for index, status in enumerate((
            "contradicted", "ambiguous", "stale", "unsupported",
        )):
            if index:
                self._fresh_draft()
            revision = await self._compile_claim(
                "The review window is 30 days. [S1]",
                proposition="The review period lasts thirty days",
                claim_type="factual", status=status,
            )
            claim = self.conn.execute(
                "SELECT id, status, severity, span_start, span_end "
                "FROM draft_claims WHERE revision_id = ?", (revision["id"],),
            ).fetchone()
            self.assertEqual(claim["status"], status)
            self.assertEqual(claim["severity"], "blocker")
            self.assertIsNone(claim["span_start"])
            self.assertIsNone(claim["span_end"])
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM draft_claim_sources WHERE claim_id = ?",
                (claim["id"],),
            ).fetchone()[0], 0)
            self.assertEqual(revision["fact_status"], "findings")

    async def test_exact_user_assignment_is_traceable_in_each_allowed_field(self):
        for index, field in enumerate((
            "purpose", "additional_instructions", "must_include",
        )):
            if index:
                self._fresh_draft()
            brief = json.loads(self.conn.execute(
                "SELECT brief_json FROM drafts WHERE id = ?", (self.draft_id,),
            ).fetchone()[0])
            brief[field] = ([self.RECOMMENDATION] if field == "must_include"
                            else "Please explain: " + self.RECOMMENDATION)
            self.conn.execute("UPDATE drafts SET brief_json = ? WHERE id = ?",
                              (json.dumps(brief), self.draft_id))
            self.conn.commit()
            await self._compile_claim(self.RECOMMENDATION,
                                      claim_type="opinion", status="opinion")
            self.assertFalse(self._recommendation_findings(), field)

    async def test_assignment_overlap_and_partial_words_are_not_provenance(self):
        brief = json.loads(self.conn.execute(
            "SELECT brief_json FROM drafts WHERE id = ?", (self.draft_id,),
        ).fetchone()[0])
        brief["purpose"] = "Discuss the board, review window and abolition."
        brief["additional_instructions"] = "Un" + self.RECOMMENDATION
        self.conn.execute("UPDATE drafts SET brief_json = ? WHERE id = ?",
                          (json.dumps(brief), self.draft_id))
        self.conn.commit()
        await self._compile_claim(self.RECOMMENDATION,
                                  claim_type="opinion", status="opinion")
        self.assertTrue(self._recommendation_findings())

    async def test_exact_immutable_source_passage_is_traceable(self):
        source = replace(DOC_SOURCE, passage=self.RECOMMENDATION,
                         content_sha256=sha256_text(self.RECOMMENDATION))
        self.conn.execute("UPDATE files SET file_hash = ? WHERE id = ?",
                          (source.content_sha256, source.file_id))
        self.conn.commit()
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=self.RECOMMENDATION)],
            fact=[fact_json(proposition=self.RECOMMENDATION,
                            claim_type="opinion", status="opinion")],
        ))
        await self._run(model=model, retriever=FakeRetriever(sources=(source,)))
        self.assertIsNotNone(self._current_revision(), dict(self._job_row()))
        self.assertFalse(self._recommendation_findings())

    async def test_historical_quotation_and_factual_obligation_are_not_actions(self):
        cases = (
            ('In 2019 the chair said, "' + self.RECOMMENDATION + '"',
             self.RECOMMENDATION),
            ("The law requires the board to retain records for thirty days.", None),
            ("Under the law, the board must retain records for thirty days.", None),
            ("Under the law, the board shall retain records for thirty days.", None),
        )
        for index, (text, proposition) in enumerate(cases):
            if index:
                self._fresh_draft()
            await self._compile_claim(text, proposition=proposition,
                                      claim_type="factual", status="supported")
            self.assertFalse(self._recommendation_findings(), text)

    async def test_opposite_source_proposition_does_not_ground_negated_action(self):
        source_text = "We should adopt a new levy."
        text = "We should not adopt a new levy."
        source = replace(DOC_SOURCE, passage=source_text,
                         content_sha256=sha256_text(source_text))
        self.conn.execute("UPDATE files SET file_hash = ? WHERE id = ?",
                          (source.content_sha256, source.file_id))
        self.conn.commit()
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=text)],
            fact=[fact_json(proposition=text, claim_type="opinion", status="opinion")],
        ))
        await self._run(model=model, retriever=FakeRetriever(sources=(source,)))
        self.assertIsNotNone(self._current_revision(), dict(self._job_row()))
        self.assertTrue(self._recommendation_findings())

    async def test_quoted_occurrence_does_not_hide_an_unquoted_action(self):
        text = 'The chair said, "' + self.RECOMMENDATION + '"\n\n'
        text += self.RECOMMENDATION
        await self._compile_claim(text, proposition=self.RECOMMENDATION,
                                  claim_type="opinion", status="opinion")
        self.assertTrue(self._recommendation_findings())
        revision = self._current_revision()
        action_start = revision["content_md"].rindex(self.RECOMMENDATION)
        claim = self.conn.execute(
            "SELECT span_start, span_end FROM draft_claims WHERE revision_id = ?",
            (revision["id"],),
        ).fetchone()
        self.assertEqual(claim["span_start"], action_start)
        self.assertEqual(claim["span_end"], action_start + len(self.RECOMMENDATION))
        finding = self.conn.execute(
            "SELECT span_start, span_end FROM draft_findings "
            "WHERE revision_id = ? AND rule_id = 'fact.untraceable_recommendation'",
            (revision["id"],),
        ).fetchone()
        self.assertEqual(finding["span_start"], action_start)
        self.assertEqual(finding["span_end"], action_start + len(self.RECOMMENDATION))

    async def test_legal_frame_does_not_exempt_an_explicit_proposal(self):
        text = "Under the law, we should adopt a new levy."
        await self._compile_claim(text, claim_type="opinion", status="opinion")
        self.assertTrue(self._recommendation_findings())

    async def test_quoted_object_does_not_exempt_a_directive(self):
        text = 'The board should abolish the "review window".'
        await self._compile_claim(text, claim_type="opinion", status="opinion")
        self.assertTrue(self._recommendation_findings())

    async def test_closed_directive_forms_are_checked_independently_of_type(self):
        for index, text in enumerate((
            "Abolish the review window.",
            "The board ought to abolish the review window.",
            "The board needs to abolish the review window.",
            "We propose to abolish the review window.",
            "I recommend: abolish the review window.",
            "We need to adopt a new levy.",
            "We should not adopt a new levy.",
        )):
            if index:
                self._fresh_draft()
            await self._compile_claim(text, claim_type="opinion", status="opinion")
            self.assertTrue(self._recommendation_findings(), text)

    async def test_descriptive_action_nouns_keep_model_opinion_without_action_blocker(self):
        cases = (
            "Change in enrollment was 4% in 2024.",
            "Increase in fees was 4% in 2024.",
            "Cut of meat was 50 grams.",
            "Change in enrollment is not a proposal.",
            "Increase in fees was not unexpected.",
            "Cut of meat is a descriptive noun phrase.",
        )
        for index, text in enumerate(cases):
            if index:
                self._fresh_draft()
            with self.subTest(text=text):
                revision = await self._compile_claim(
                    text, claim_type="opinion", status="opinion",
                )
                self.assertFalse(self._recommendation_findings(), text)
                claim = self._claims(revision["id"])[0]
                self.assertEqual(claim["status"], "opinion")

    async def test_nominal_action_words_do_not_block_or_demote_claims(self):
        cases = (
            (
                "Lower Manhattan saw flooding.",
                "The flood affected the lower part of Manhattan.",
            ),
            (
                "Stop signs were installed.",
                "Installation of stop signs was completed.",
            ),
            (
                "Fund managers reported gains.",
                "Managers of the fund disclosed gains.",
            ),
            (
                "Change management is a priority.",
                "The priority is management of change.",
            ),
            (
                "Change in leadership followed the vote.",
                "Following the vote, leadership changed.",
            ),
            (
                "Increase in fees took effect in 2024.",
                "Fees went up starting in 2024.",
            ),
        )
        classifications = (
            ("opinion", "opinion", None),
            ("factual", "supported", "source"),
        )
        run_index = 0
        for text, source_passage in cases:
            for claim_type, status, source_mode in classifications:
                if run_index:
                    self._fresh_draft()
                run_index += 1
                with self.subTest(
                    text=text, claim_type=claim_type, status=status,
                ):
                    retriever = FakeRetriever(empty=True)
                    if source_mode:
                        source = replace(
                            DOC_SOURCE,
                            passage=source_passage,
                            content_sha256=sha256_text(source_passage),
                        )
                        self.conn.execute(
                            "UPDATE files SET file_hash = ? WHERE id = ?",
                            (source.content_sha256, source.file_id),
                        )
                        self.conn.commit()
                        retriever = FakeRetriever(sources=(source,))
                    model = FakeModel(happy_responses(
                        draft=[draft_section_json(markdown=text)],
                        fact=[fact_json(
                            proposition=text, claim_type=claim_type, status=status,
                        )],
                    ))
                    await self._run(model=model, retriever=retriever)
                    revision = self._current_revision()
                    self.assertIsNotNone(revision, dict(self._job_row()))
                    self.assertFalse(self._recommendation_findings(), text)
                    claim = self._claims(revision["id"])[0]
                    self.assertEqual(claim["status"], status)

    async def test_factual_single_word_subjects_keep_claim_classification(self):
        cases = (
            ("Change was slow.", "The transition took time."),
            ("Increase is expected.", "Growth was anticipated."),
            ("Change is inevitable.", "The transition cannot be avoided."),
            ("Ban was upheld.", "The prohibition remained in force after review."),
            ("Fund managers reported gains years earlier.",
             "The fund staff disclosed profits long before now."),
        )
        classifications = (("opinion", "opinion", None), ("factual", "supported", "source"))
        run_index = 0
        for text, source_passage in cases:
            for claim_type, status, source_mode in classifications:
                if run_index:
                    self._fresh_draft()
                run_index += 1
                with self.subTest(text=text, claim_type=claim_type):
                    retriever = FakeRetriever(empty=True)
                    if source_mode:
                        source = replace(DOC_SOURCE, passage=source_passage,
                                         content_sha256=sha256_text(source_passage))
                        self.conn.execute("UPDATE files SET file_hash = ? WHERE id = ?",
                                          (source.content_sha256, source.file_id))
                        self.conn.commit()
                        retriever = FakeRetriever(sources=(source,))
                    model = FakeModel(happy_responses(
                        draft=[draft_section_json(markdown=text)],
                        fact=[fact_json(proposition=text, claim_type=claim_type, status=status)],
                    ))
                    await self._run(model=model, retriever=retriever)
                    revision = self._current_revision()
                    self.assertIsNotNone(revision, dict(self._job_row()))
                    finding = self.conn.execute(
                        "SELECT rule_id, severity, waivable FROM draft_findings "
                        "WHERE revision_id = ? AND rule_id = 'fact.untraceable_recommendation'",
                        (revision["id"],),
                    ).fetchall()
                    self.assertEqual(finding, [])
                    claim = self._claims(revision["id"])[0]
                    self.assertEqual(claim["status"], status)

    async def test_reduced_relative_imperatives_block_both_model_classifications(self):
        cases = (
            "Replace pipes installed decades ago.",
            "Retain workers hired months earlier.",
            "Fund workers hired years earlier.",
            "Replace pipes installed the previous year.",
            "Retain workers hired Monday.",
            "Replace pipes installed outdoors.",
        )
        classifications = (("opinion", "opinion"), ("factual", "supported"))
        run_index = 0
        for text in cases:
            for claim_type, status in classifications:
                if run_index:
                    self._fresh_draft()
                run_index += 1
                with self.subTest(text=text, claim_type=claim_type):
                    revision = await self._compile_claim(text, claim_type=claim_type, status=status)
                    rows = self.conn.execute(
                        "SELECT rule_id, severity, waivable FROM draft_findings "
                        "WHERE revision_id = ? AND rule_id = 'fact.untraceable_recommendation'",
                        (revision["id"],),
                    ).fetchall()
                    self.assertEqual(len(rows), 1, text)
                    self.assertEqual(rows[0]["severity"], "blocker")
                    self.assertEqual(rows[0]["waivable"], 0)
                    claim = self._claims(revision["id"])[0]
                    self.assertEqual(claim["status"], "unsupported")

    async def test_protected_desk_refusals_report_protection_for_both_desks(self):
        text = 'The chair said, "The review window remains open."'
        report = json.dumps({
            "edits": [{
                "section_id": "sec-01", "before_excerpt": "review window",
                "after_excerpt": "appeal period", "category": "precision",
                "rationale": "Use clearer wording", "semantic_change": False,
                "code": "clarity",
            }],
            "findings": [],
        })
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=text)],
            copy=[report], standards=[report],
            fact=[fact_json(proposition="The chair said")],
        ))
        await self._run(model=model)
        revision = self._current_revision()
        self.assertIsNotNone(revision, dict(self._job_row()))
        self.assertEqual(revision["content_md"], text)
        for stage in ("copy", "standards"):
            with self.subTest(stage=stage):
                findings = self.conn.execute(
                    "SELECT severity, message, original_text, suggestion "
                    "FROM draft_findings WHERE revision_id = ? AND rule_id = ?",
                    (revision["id"], f"{stage}.edit_invalidated"),
                ).fetchall()
                self.assertEqual(len(findings), 1)
                self.assertEqual(findings[0]["severity"], "warning")
                self.assertIn("protected", findings[0]["message"])
                self.assertNotIn("invalidated by an overlapping edit", findings[0]["message"])
                self.assertEqual(findings[0]["original_text"], "review window")
                self.assertEqual(findings[0]["suggestion"], "appeal period")

    async def test_prepositional_imperatives_and_nominal_subject_modals_still_block(self):
        cases = (
            "Change the enrollment policy now.",
            "Increase in stages.",
            "Stop in the hallway.",
            "Stop in the hallway if it is smoky.",
            "Change in enrollment should increase participation.",
            "Stop the heated debate.",
            "Fund managers who reported losses.",
            "Fund managers reported as needy.",
            "Change management so it is effective.",
            "Change management should increase participation.",
            "Stop signs painted red.",
            "Fund managers with reported gains.",
        )
        for index, text in enumerate(cases):
            if index:
                self._fresh_draft()
            with self.subTest(text=text):
                revision = await self._compile_claim(
                    text, claim_type="opinion", status="opinion",
                )
                findings = self._recommendation_findings()
                self.assertEqual(len(findings), 1, text)
                self.assertEqual(findings[0]["severity"], "blocker")
                persisted = self.conn.execute(
                    "SELECT waivable FROM draft_findings "
                    "WHERE revision_id = ? AND rule_id = ?",
                    (revision["id"], "fact.untraceable_recommendation"),
                ).fetchall()
                self.assertEqual(len(persisted), 1)
                self.assertEqual(persisted[0]["waivable"], 0)
                self.assertEqual(self._claims(revision["id"])[0]["status"], "unsupported")


    async def test_ambiguous_reduced_relative_imperatives_block_both_model_classifications(self):
        cases = (
            "Retain workers hired overseas.",
            "Retain workers hired weeks before.",
            "Replace pipes installed upstairs.",
            "Retain workers hired Mondays.",
            "Retain workers hired before the merger.",
            "Retain workers hired prior to 2020.",
            "Replace pipes installed back in 1998.",
            "Retain workers hired during winter.",
            "Retain workers hired a month ago.",
            "Replace pipes installed in Springfield.",
            "Retain workers hired the previous summer.",
            "Replace pipes installed last winter.",
            "Retain workers hired Overseas.",
            "Fund reported gains.",
            "Retain managers reported gains.",
            "Retain Managers saw flooding.",
        )
        classifications = (("opinion", "opinion"), ("factual", "supported"))
        run_index = 0
        for text in cases:
            for claim_type, status in classifications:
                if run_index:
                    self._fresh_draft()
                run_index += 1
                with self.subTest(text=text, claim_type=claim_type, status=status):
                    revision = await self._compile_claim(
                        text, claim_type=claim_type, status=status,
                    )
                    rows = self.conn.execute(
                        "SELECT rule_id, severity, waivable FROM draft_findings "
                        "WHERE revision_id = ? AND rule_id = 'fact.untraceable_recommendation'",
                        (revision["id"],),
                    ).fetchall()
                    self.assertEqual(len(rows), 1, text)
                    self.assertEqual(rows[0]["rule_id"], "fact.untraceable_recommendation")
                    self.assertEqual(rows[0]["severity"], "blocker")
                    self.assertEqual(rows[0]["waivable"], 0)
                    self.assertEqual(self._claims(revision["id"])[0]["status"], "unsupported")

    async def test_leading_time_adverbs_before_bare_actions_block_both_model_classifications(self):
        cases = (
            "Immediately replace pipes.",
            "Promptly retain workers.",
            "Now replace pipes.",
        )
        classifications = (("opinion", "opinion"), ("factual", "supported"))
        run_index = 0
        for text in cases:
            for claim_type, status in classifications:
                if run_index:
                    self._fresh_draft()
                run_index += 1
                with self.subTest(text=text, claim_type=claim_type, status=status):
                    revision = await self._compile_claim(
                        text, claim_type=claim_type, status=status,
                    )
                    rows = self.conn.execute(
                        "SELECT rule_id, severity, waivable FROM draft_findings "
                        "WHERE revision_id = ? AND rule_id = 'fact.untraceable_recommendation'",
                        (revision["id"],),
                    ).fetchall()
                    self.assertEqual(len(rows), 1, text)
                    self.assertEqual(rows[0]["rule_id"], "fact.untraceable_recommendation")
                    self.assertEqual(rows[0]["severity"], "blocker")
                    self.assertEqual(rows[0]["waivable"], 0)
                    self.assertEqual(self._claims(revision["id"])[0]["status"], "unsupported")
