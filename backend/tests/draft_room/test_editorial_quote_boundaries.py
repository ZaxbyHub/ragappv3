"""Quote-boundary regressions for issue #1403; no live model required."""

import json
import unittest

from app.services.draft_pipeline import _apply_edits, _protected_quote_spans
from app.services.draft_prompts import CopyEdit
from tests.draft_room.test_issue517_facts_acceptance import (
    FakeModel,
    FakeRetriever,
    Issue517PipelineBase,
    draft_section_json,
    fact_json,
    happy_responses,
)

ACTION = "The board should abolish the review window."
INCH_MANUSCRIPT = (
    'The 12" pipes failed.\n\n'
    + ACTION
    + '\n\nThe chair called it "historic."'
)


def editorial_edit(before, after):
    return CopyEdit(
        section_id="sec-01",
        before_excerpt=before,
        after_excerpt=after,
        category="precision",
        rationale="Correct the selected wording",
        semantic_change=False,
    )


class TestQuoteBoundaryEdits(unittest.TestCase):
    def test_inch_mark_does_not_protect_the_unquoted_recommendation(self):
        result = _apply_edits(
            INCH_MANUSCRIPT,
            [editorial_edit("abolish", "retain")],
            protected_spans=_protected_quote_spans(INCH_MANUSCRIPT),
        )
        self.assertEqual(result.text, INCH_MANUSCRIPT.replace("abolish", "retain"))
        self.assertEqual(len(result.applied_edits), 1)
        self.assertFalse(result.unapplied_edits)

    def test_dimension_and_hyphenated_inch_marks_do_not_close_a_quote(self):
        for measurement in ('12" × 24"', '12"-wide', '12"–wide'):
            with self.subTest(measurement=measurement):
                text = 'Before. "The ' + measurement + ' panels failed.\nRepair remains necessary." After.'
                result = _apply_edits(
                    text,
                    [editorial_edit("Repair", "Replacement")],
                    protected_spans=_protected_quote_spans(text),
                )
                self.assertEqual(result.text, text)
                self.assertEqual(len(result.unapplied_edits), 1)

    def test_crlf_soft_breaks_remain_inside_both_quote_styles(self):
        for opening, closing in (('"', '"'), ("“", "”")):
            with self.subTest(opening=opening):
                text = "Before. " + opening + "First line.\r\nSecond line." + closing + " After."
                result = _apply_edits(
                    text,
                    [editorial_edit("Second", "Changed")],
                    protected_spans=_protected_quote_spans(text),
                )
                self.assertEqual(result.text, text)
                self.assertEqual(len(result.unapplied_edits), 1)

    def test_inch_mark_does_not_unprotect_the_real_later_quote(self):
        result = _apply_edits(
            INCH_MANUSCRIPT,
            [editorial_edit("historic", "ordinary")],
            protected_spans=_protected_quote_spans(INCH_MANUSCRIPT),
        )
        self.assertEqual(result.text, INCH_MANUSCRIPT)
        self.assertFalse(result.applied_edits)
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_paired_straight_and_curly_single_newline_quotes_remain_protected(self):
        for opening, closing in (('"', '"'), ("“", "”")):
            with self.subTest(opening=opening):
                quote = opening + 'One said \\"hello\\".\nSecond sentence.' + closing
                text = "Before. " + quote + " After."
                spans = _protected_quote_spans(text)
                self.assertIn((text.index(opening), text.index(opening) + len(quote)), spans)
                result = _apply_edits(
                    text,
                    [editorial_edit("hello", "goodbye"), editorial_edit("Second", "Changed")],
                    protected_spans=spans,
                )
                self.assertEqual(result.text, text)
                self.assertEqual(len(result.unapplied_edits), 2)

    def test_inch_mark_inside_a_legitimate_quote_does_not_close_it(self):
        text = 'Before. "The 12" pipes failed.\nRepair remains necessary." After.'
        result = _apply_edits(
            text,
            [editorial_edit("Repair", "Replacement")],
            protected_spans=_protected_quote_spans(text),
        )
        self.assertEqual(result.text, text)
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_preservation_disabled_allows_the_same_quoted_edit(self):
        result = _apply_edits(
            INCH_MANUSCRIPT,
            [editorial_edit("historic", "ordinary")],
            protected_spans=[],
        )
        self.assertEqual(result.text, INCH_MANUSCRIPT.replace("historic", "ordinary"))
        self.assertEqual(len(result.applied_edits), 1)

    def test_ordinary_straight_quotes_do_not_cross_a_blank_paragraph(self):
        text = 'The chair said "Earlier words.\n\n' + ACTION + '\n\nLater words."'
        result = _apply_edits(
            text,
            [editorial_edit("abolish", "retain")],
            protected_spans=_protected_quote_spans(text),
        )
        self.assertEqual(result.text, text.replace("abolish", "retain"))
        self.assertEqual(len(result.applied_edits), 1)

    def test_unclosed_curly_quote_does_not_protect_a_later_unquoted_paragraph(self):
        text = 'She said “unfinished.\n\n' + ACTION + '\n\nShe said “done.”'
        spans = _protected_quote_spans(text)
        later_open = text.rindex("“")
        self.assertEqual(spans, [(later_open, len(text))])

        result = _apply_edits(
            text,
            [editorial_edit("abolish", "retain")],
            protected_spans=spans,
        )
        self.assertEqual(result.text, text.replace("abolish", "retain"))
        self.assertEqual(len(result.applied_edits), 1)
        self.assertFalse(result.unapplied_edits)

    def test_same_paragraph_stray_curly_opener_does_not_protect_later_text(self):
        text = 'She said “unfinished. ' + ACTION + ' She said “done.”'
        later_open = text.rindex("“")
        closing = text.rindex("”") + 1
        spans = _protected_quote_spans(text)
        self.assertEqual(spans, [(later_open, closing)])

        result = _apply_edits(
            text,
            [editorial_edit("abolish", "retain")],
            protected_spans=spans,
        )
        self.assertEqual(result.text, text.replace("abolish", "retain"))
        self.assertEqual(len(result.applied_edits), 1)
        self.assertFalse(result.unapplied_edits)

    def test_same_rune_nested_curly_quote_protects_its_full_outer_span(self):
        text = 'She said “The chair called it “historic.” ' + ACTION + '”'
        opening = text.index("“")
        closing = text.rindex("”") + 1
        spans = _protected_quote_spans(text)
        self.assertEqual(spans, [(opening, closing)])

        result = _apply_edits(
            text,
            [editorial_edit("abolish", "retain")],
            protected_spans=spans,
        )
        self.assertEqual(result.text, text)
        self.assertFalse(result.applied_edits)
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_stray_curly_opener_does_not_consume_a_complete_ascii_quote(self):
        text = 'She said “unfinished. The chair said "historic."'
        opening = text.index('"')
        closing = text.rindex('"') + 1
        spans = _protected_quote_spans(text)
        self.assertEqual(spans, [(opening, closing)])

        result = _apply_edits(
            text,
            [editorial_edit("historic", "ordinary")],
            protected_spans=spans,
        )
        self.assertEqual(result.text, text)
        self.assertFalse(result.applied_edits)
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_stray_ascii_opener_does_not_consume_a_complete_curly_quote(self):
        text = 'She said "unfinished. The chair said “historic.”'
        opening = text.index("“")
        closing = text.rindex("”") + 1
        spans = _protected_quote_spans(text)
        self.assertEqual(spans, [(opening, closing)])

        result = _apply_edits(
            text,
            [editorial_edit("historic", "ordinary")],
            protected_spans=spans,
        )
        self.assertEqual(result.text, text)
        self.assertFalse(result.applied_edits)
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_ascii_quote_curly_opener_is_literal_inside_complete_curly_quote(self):
        text = 'She said “The label was "a literal “ marker." ' + ACTION + '”'
        opening = text.index("“")
        closing = text.rindex("”") + 1
        spans = _protected_quote_spans(text)
        self.assertEqual(spans, [(opening, closing)])

        result = _apply_edits(
            text,
            [editorial_edit("abolish", "retain")],
            protected_spans=spans,
        )
        self.assertEqual(result.text, text)
        self.assertFalse(result.applied_edits)
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_each_curly_continuation_paragraph_stays_protected(self):
        text = (
            'The chair said “The recommendation started in the room.\n\n'
            '“' + ACTION + '\n\n'
            '“The final paragraph ended the quotation.”'
        )
        opening = text.index("“")
        closing = text.rindex("”") + 1
        self.assertIn((opening, closing), _protected_quote_spans(text))

        result = _apply_edits(
            text,
            [editorial_edit("abolish", "retain")],
            protected_spans=_protected_quote_spans(text),
        )
        self.assertEqual(result.text, text)
        self.assertFalse(result.applied_edits)
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_explicit_markdown_quote_block_stays_protected_across_quoted_blank_lines(self):
        for indent in ("", "   "):
            with self.subTest(indent=indent):
                text = "\n".join(
                    indent + line for line in (
                        "> The chair said: Earlier words.",
                        ">",
                        "> " + ACTION,
                        ">",
                        "> Later words.",
                    )
                )
                result = _apply_edits(
                    text,
                    [editorial_edit("abolish", "retain")],
                    protected_spans=_protected_quote_spans(text),
                )
                self.assertEqual(result.text, text)
                self.assertEqual(len(result.unapplied_edits), 1)

    def test_numeric_word_before_a_real_closing_quote_does_not_open_an_inch_mark(self):
        text = 'The chair said "It was 12" yesterday.'
        start = text.index('"')
        end = text.index('"', start + 1) + 1
        self.assertIn((start, end), _protected_quote_spans(text))
        result = _apply_edits(
            text,
            [editorial_edit("12", "13")],
            protected_spans=_protected_quote_spans(text),
        )
        self.assertEqual(result.text, text)
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_curly_outer_quote_contains_an_ascii_measurement_mark(self):
        text = 'Before. “The 12" pipes failed.\nRepair remains necessary.” After.'
        result = _apply_edits(
            text,
            [editorial_edit("Repair", "Replacement")],
            protected_spans=_protected_quote_spans(text),
        )
        self.assertEqual(result.text, text)
        self.assertEqual(len(result.unapplied_edits), 1)


class TestQuoteBoundaryFacts(Issue517PipelineBase):
    async def _assert_action_is_a_persisted_nonwaivable_blocker(self, text):
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=text)],
            fact=[fact_json(
                proposition=ACTION, claim_type="opinion", status="opinion", labels=(),
            )],
        ))
        await self._run(model=model, retriever=FakeRetriever(empty=True))
        revision = self._current_revision()
        self.assertIsNotNone(revision, dict(self._job_row()))
        claim = self.conn.execute(
            "SELECT id, status, severity, span_start, span_end "
            "FROM draft_claims WHERE revision_id = ?", (revision["id"],),
        ).fetchone()
        self.assertIsNotNone(claim)
        self.assertEqual(claim["status"], "unsupported")
        self.assertEqual(claim["severity"], "blocker")
        self.assertEqual(claim["span_start"], revision["content_md"].index(ACTION))
        self.assertEqual(claim["span_end"], claim["span_start"] + len(ACTION))
        findings = self.conn.execute(
            "SELECT severity, waivable FROM draft_findings "
            "WHERE revision_id = ? AND rule_id = 'fact.untraceable_recommendation'",
            (revision["id"],),
        ).fetchall()
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["severity"], "blocker")
        self.assertEqual(findings[0]["waivable"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM draft_claim_sources WHERE claim_id = ?",
            (claim["id"],),
        ).fetchone()[0], 0)
        self.assertEqual(revision["fact_status"], "findings")

    async def test_inch_mark_cannot_exempt_an_unassigned_action(self):
        await self._assert_action_is_a_persisted_nonwaivable_blocker(INCH_MANUSCRIPT)

    async def test_unclosed_quote_cannot_exempt_a_later_unquoted_action(self):
        # An unmatched straight mark cannot protect a later paragraph.
        await self._assert_action_is_a_persisted_nonwaivable_blocker(
            'The chair began "an unfinished note.\n\n' + ACTION,
        )

    async def test_unclosed_curly_quote_cannot_exempt_a_later_unquoted_action(self):
        await self._assert_action_is_a_persisted_nonwaivable_blocker(
            'She said “unfinished.\n\n' + ACTION + '\n\nShe said “done.”',
        )

    async def test_same_paragraph_stray_curly_opener_cannot_exempt_an_action(self):
        await self._assert_action_is_a_persisted_nonwaivable_blocker(
            'She said “unfinished. ' + ACTION + ' She said “done.”',
        )

    async def test_curly_closer_inside_ascii_quote_cannot_exempt_an_action(self):
        await self._assert_action_is_a_persisted_nonwaivable_blocker(
            'She said “unfinished. ' + ACTION
            + ' The label was "a closing ” marker."',
        )

    async def test_mispaired_marks_cannot_exempt_an_unquoted_paragraph(self):
        await self._assert_action_is_a_persisted_nonwaivable_blocker(
            'A note ended with an unmatched mark"\n\n'
            + ACTION
            + '\n\nA later note began "without a close.',
        )

    async def test_ordinary_straight_quote_paragraphs_do_not_exempt_the_action(self):
        await self._assert_action_is_a_persisted_nonwaivable_blocker(
            'The chair said "Earlier words.\n\n' + ACTION + '\n\nLater words."',
        )

    async def test_explicit_markdown_quotation_is_historical_across_quoted_blank_lines(self):
        text = '\n'.join((
            '> The chair said: Earlier words.',
            '>',
            '> ' + ACTION,
            '>',
            '> Later words.',
        ))
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=text)],
            fact=[fact_json(
                proposition=ACTION, claim_type="opinion", status="opinion", labels=(),
            )],
        ))
        await self._run(model=model, retriever=FakeRetriever(empty=True))
        revision = self._current_revision()
        self.assertIsNotNone(revision, dict(self._job_row()))
        findings = self.conn.execute(
            "SELECT id FROM draft_findings WHERE revision_id = ? "
            "AND rule_id = 'fact.untraceable_recommendation'", (revision["id"],),
        ).fetchall()
        self.assertFalse(findings)
        claim = self.conn.execute(
            "SELECT status FROM draft_claims WHERE revision_id = ?", (revision["id"],),
        ).fetchone()
        self.assertIsNotNone(claim)
        self.assertEqual(claim["status"], "opinion")

    async def test_explicit_curly_continuation_keeps_a_recommendation_quoted(self):
        text = (
            'She said “The discussion began earlier.\n\n'
            '“' + ACTION + '\n\n'
            '“The discussion ended here.”'
        )
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=text)],
            fact=[fact_json(
                proposition=ACTION, claim_type="opinion", status="opinion",
            )],
        ))
        await self._run(model=model, retriever=FakeRetriever(empty=True))
        revision = self._current_revision()
        self.assertIsNotNone(revision, dict(self._job_row()))
        findings = self.conn.execute(
            "SELECT id FROM draft_findings WHERE revision_id = ? "
            "AND rule_id = 'fact.untraceable_recommendation'", (revision["id"],),
        ).fetchall()
        self.assertFalse(findings)
        claim = self.conn.execute(
            "SELECT status FROM draft_claims WHERE revision_id = ?", (revision["id"],),
        ).fetchone()
        self.assertIsNotNone(claim)
        self.assertEqual(claim["status"], "opinion")

    async def test_same_rune_nested_curly_quote_keeps_its_tail_historical(self):
        text = 'She said “The chair called it “historic.” ' + ACTION + '”'
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=text)],
            fact=[fact_json(
                proposition=ACTION, claim_type="opinion", status="opinion",
            )],
        ))
        await self._run(model=model, retriever=FakeRetriever(empty=True))
        revision = self._current_revision()
        self.assertIsNotNone(revision, dict(self._job_row()))
        findings = self.conn.execute(
            "SELECT id FROM draft_findings WHERE revision_id = ? "
            "AND rule_id = 'fact.untraceable_recommendation'", (revision["id"],),
        ).fetchall()
        self.assertFalse(findings)
        claim = self.conn.execute(
            "SELECT status FROM draft_claims WHERE revision_id = ?", (revision["id"],),
        ).fetchone()
        self.assertIsNotNone(claim)
        self.assertEqual(claim["status"], "opinion")


class TestQuoteBoundaryDeskEdits(Issue517PipelineBase):
    async def _assert_desk_can_edit_an_unquoted_middle_paragraph(self, stage):
        text = 'She said “unfinished.\n\n' + ACTION + '\n\nShe said “done.”'
        edit = {
            "section_id": "sec-01",
            "before_excerpt": "abolish",
            "after_excerpt": "retain",
            "category": "precision",
            "rationale": "Use the requested wording",
            "semantic_change": False,
        }
        report = json.dumps({"edits": [edit], "findings": []})
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=text)],
            fact=[fact_json(
                proposition="unfinished", claim_type="opinion", status="opinion",
            )],
            **{stage: [report]},
        ))
        await self._run(model=model, retriever=FakeRetriever(empty=True))
        revision = self._current_revision()
        self.assertIsNotNone(revision, dict(self._job_row()))
        self.assertEqual(
            revision["content_md"],
            text.replace("abolish", "retain"),
            f"{stage}: the unquoted middle paragraph remains editable",
        )

    async def test_copy_can_edit_an_unquoted_middle_paragraph(self):
        await self._assert_desk_can_edit_an_unquoted_middle_paragraph("copy")

    async def test_standards_can_edit_an_unquoted_middle_paragraph(self):
        await self._assert_desk_can_edit_an_unquoted_middle_paragraph("standards")

    async def _assert_desk_can_edit_same_paragraph_text_after_stray_curly_opener(
        self, stage,
    ):
        text = 'She said “unfinished. ' + ACTION + ' She said “done.”'
        edit = {
            "section_id": "sec-01",
            "before_excerpt": "abolish",
            "after_excerpt": "retain",
            "category": "precision",
            "rationale": "Use the requested wording",
            "semantic_change": False,
        }
        report = json.dumps({"edits": [edit], "findings": []})
        model = FakeModel(happy_responses(
            draft=[draft_section_json(markdown=text)],
            fact=[fact_json(
                proposition="unfinished", claim_type="opinion", status="opinion",
            )],
            **{stage: [report]},
        ))
        await self._run(model=model, retriever=FakeRetriever(empty=True))
        revision = self._current_revision()
        self.assertIsNotNone(revision, dict(self._job_row()))
        self.assertEqual(
            revision["content_md"],
            text.replace("abolish", "retain"),
            f"{stage}: text after the stray opener remains editable",
        )

    async def test_copy_can_edit_same_paragraph_text_after_stray_curly_opener(self):
        await self._assert_desk_can_edit_same_paragraph_text_after_stray_curly_opener(
            "copy",
        )

    async def test_standards_can_edit_same_paragraph_text_after_stray_curly_opener(
        self,
    ):
        await self._assert_desk_can_edit_same_paragraph_text_after_stray_curly_opener(
            "standards",
        )
