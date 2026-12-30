"""Behavioral checks for the editorial desk contract in issue #1403."""

import json
import unittest

from pydantic import ValidationError

from app.services.draft_pipeline import _apply_edits
from app.services.draft_prompts import CopyEdit, CopyModelReport, StandardsModelReport
from app.services.draft_store import sha256_text
from tests.draft_room.test_issue517_facts_acceptance import (
    FakeModel,
    FakeRetriever,
    Issue517PipelineBase,
    draft_section_json,
    fact_json,
    happy_responses,
    no_edits_json,
)


def _edit(before, after, **fields):
    return {
        "section_id": "sec-01",
        "before_excerpt": before,
        "after_excerpt": after,
        "category": "precision",
        "rationale": "Editorial correction",
        "semantic_change": False,
        **fields,
    }


class TestParagraphEdits(unittest.TestCase):
    def test_ac2_paragraph_identity_and_integrity_pin(self):
        text = "Repeated paragraph.\n\nRepeated paragraph."
        pin = sha256_text("Repeated paragraph.")
        addressed = _edit(
            "Repeated paragraph.",
            "Changed paragraph.",
            paragraph_id="p2",
            paragraph_sha256=pin,
        )
        result = _apply_edits(text, [CopyEdit(**addressed)])
        self.assertEqual(
            result.text,
            "Repeated paragraph.\n\nChanged paragraph.",
            "AC2: a matching paragraph pin selects the second identical paragraph",
        )
        for field, value in (("paragraph_sha256", "f" * 64), ("paragraph_id", "p9")):
            with self.subTest(field=field):
                stale = {**addressed, field: value}
                result = _apply_edits(text, [CopyEdit(**stale)])
                self.assertEqual(
                    result.text, text, "AC2: stale paragraph address must not apply"
                )
                self.assertEqual(
                    len(result.unapplied_edits), 1, "AC2: surface a stale address"
                )
        unique = "A unique old phrase."
        stale_unique = CopyEdit(
            **_edit(
                "old",
                "new",
                paragraph_id="p1",
                paragraph_sha256="f" * 64,
            )
        )
        result = _apply_edits(unique, [stale_unique])
        self.assertEqual(
            result.text,
            unique,
            "AC2: stale pins must not fall back to a unique excerpt",
        )
        self.assertEqual(
            len(result.unapplied_edits), 1, "AC2: a stale unique excerpt is surfaced"
        )
        result = _apply_edits(unique, [CopyEdit(**_edit("old", "new"))])
        self.assertEqual(
            result.text, "A unique new phrase.", "AC2: legacy excerpt pins still work"
        )
        self.assertEqual(result.applied_edits[0].before_sha256, sha256_text("old"))


class TestDeletionWhitespace(unittest.TestCase):
    def test_ac3_deletion_collapses_only_the_created_blank_lines(self):
        text = "First.\n\nRemove this paragraph.\n\n\nLast.\n\n\n\nElsewhere."
        edit = CopyEdit(
            section_id="sec-01",
            before_excerpt="Remove this paragraph.",
            after_excerpt="",
            category="precision",
            rationale="Remove obsolete text",
            semantic_change=True,
        )
        result = _apply_edits(text, [edit])
        self.assertEqual(len(result.applied_edits), 1, "fixture: deletion must apply")
        self.assertEqual(
            result.text,
            "First.\n\n\nLast.\n\n\n\nElsewhere.",
            "AC3: deletion must collapse blank lines at the deletion point only",
        )


class TestEditorialFactAndQuoteContracts(Issue517PipelineBase):
    async def test_ac1_both_desks_persist_structured_codes_and_severities(self):
        copy_finding = {"code": "clarity", "message": "Clarify the wording"}
        standards_finding = {"code": "factuality", "message": "Verify the premise"}
        for schema, finding in (
            (CopyModelReport, copy_finding),
            (StandardsModelReport, standards_finding),
        ):
            try:
                schema.model_validate({"edits": [], "findings": [finding]})
            except ValidationError:
                self.fail(
                    "AC1: desk reports must accept structured code and message findings"
                )
        model = FakeModel(
            happy_responses(
                copy=[no_edits_json(findings=[copy_finding])],
                standards=[no_edits_json(findings=[standards_finding])],
            )
        )
        await self._run(model=model)
        rows = {
            (f["stage"], f["rule_id"], f["severity"], f["message"])
            for f in self._findings()
        }
        self.assertIn(
            ("copy", "copy.clarity", "warning", "Clarify the wording"),
            rows,
            "AC1: persist the Copy code and mapped severity",
        )
        self.assertIn(
            ("standards", "standards.factuality", "blocker", "Verify the premise"),
            rows,
            "AC1: persist the Standards code and mapped severity",
        )
        for schema in (CopyModelReport, StandardsModelReport):
            schema.model_validate({"edits": [], "findings": ["legacy finding"]})
            with self.assertRaises(
                ValidationError, msg="AC1: structured finding codes are closed"
            ):
                schema.model_validate(
                    {
                        "edits": [],
                        "findings": [{"code": "made_up_code", "message": "x"}],
                    }
                )

    async def test_ac4_unlocated_edits_use_code_severity_for_both_desks(self):
        def report(missing):
            return json.dumps(
                {
                    "edits": [_edit(missing, "replacement", code="factuality")],
                    "findings": [],
                }
            )

        model = FakeModel(
            happy_responses(
                copy=[report("copy text absent")],
                standards=[report("standards text absent")],
            )
        )
        await self._run(model=model)
        for stage in ("copy", "standards"):
            rows = [
                f
                for f in self._findings()
                if f["stage"] == stage and "not_located" in f["rule_id"]
            ]
            self.assertEqual(
                len(rows), 1, f"AC4: {stage} must persist its unapplied edit"
            )
            self.assertEqual(
                rows[0]["severity"],
                "blocker",
                f"AC4: {stage} factuality edit must retain the mapped blocker severity",
            )

    async def test_ac5_unanchored_supported_claim_is_blocked_and_not_supported(self):
        proposition = "The review window lasts thirty days"
        model = FakeModel(
            happy_responses(
                fact=[fact_json(proposition=proposition, status="supported")]
            )
        )
        await self._run(model=model)
        revision = self._current_revision()
        self.assertIsNotNone(revision, "fixture: compile must produce a revision")
        claims = self.conn.execute(
            "SELECT id, status, span_start, span_end FROM draft_claims "
            "WHERE revision_id = ? AND claim_text = ?",
            (revision["id"], proposition),
        ).fetchall()
        self.assertEqual(len(claims), 1, "AC5: retain the nonverbatim claim")
        self.assertIsNone(claims[0]["span_start"], "AC5: do not invent a span")
        self.assertIsNone(claims[0]["span_end"], "AC5: do not invent a span")
        self.assertNotEqual(
            claims[0]["status"],
            "supported",
            "AC5: unanchored claim cannot count as supported",
        )
        support = self.conn.execute(
            "SELECT COUNT(*) FROM draft_claim_sources WHERE claim_id = ? AND relationship = 'supports'",
            (claims[0]["id"],),
        ).fetchone()[0]
        self.assertEqual(
            support, 0, "AC5: unanchored claims cannot acquire supporting links"
        )
        self.assertTrue(
            any(
                f["stage"] == "fact" and f["severity"] == "blocker"
                for f in self._findings()
            ),
            "AC5: an unanchored claim must create a Fact blocker",
        )
        self.assertNotEqual(
            revision["fact_status"], "passed", "AC5: blocker affects fact status"
        )

    async def test_ac6_untraceable_recommendation_blocks_regardless_of_claim_type(self):
        recommendation = "The board should immediately abolish the review window."
        rule = "fact.untraceable_recommendation"
        for index, (claim_type, status, assigned) in enumerate(
            (
                ("opinion", "opinion", False),
                ("factual", "supported", False),
                ("opinion", "opinion", True),
            )
        ):
            if index:
                self.draft_id, self.input_id = self._make_draft_with_input()
                self.job_id = self._make_compile_job()
            if assigned:
                self.conn.execute(
                    "UPDATE drafts SET brief_json = json_set(brief_json, '$.purpose', ?) WHERE id = ?",
                    (recommendation, self.draft_id),
                )
                self.conn.commit()
            model = FakeModel(
                happy_responses(
                    draft=[draft_section_json(markdown=recommendation)],
                    fact=[
                        fact_json(
                            proposition=recommendation,
                            claim_type=claim_type,
                            status=status,
                        )
                    ],
                )
            )
            await self._run(model=model)
            revision = self._current_revision()
            self.assertIsNotNone(revision, "fixture: compile must produce a revision")
            self.assertIn(
                recommendation,
                revision["content_md"],
                "fixture: claim must be in candidate",
            )
            findings = [
                f
                for f in self._findings()
                if f["stage"] == "fact" and f["rule_id"] == rule
            ]
            if assigned:
                self.assertFalse(
                    findings, "AC6: an assigned recommendation is traceable"
                )
            else:
                self.assertTrue(
                    any(f["severity"] == "blocker" for f in findings),
                    f"AC6: untraceable recommendation must block when classified {claim_type}",
                )


class TestLockedParagraph(Issue517PipelineBase):
    MANUSCRIPT = "Approved wording must stay exactly as written."

    async def test_ac2_paragraph_edit_cannot_modify_locked_span(self):
        edit = _edit(
            "exactly as written",
            "in a different form",
            paragraph_id="p1",
            paragraph_sha256=sha256_text(self.MANUSCRIPT),
        )
        for locked in (False, True):
            if locked:
                self.draft_id, self.input_id = self._make_draft_with_input()
                self.job_id = self._make_compile_job()
                self.conn.execute(
                    "UPDATE draft_inputs SET locked_spans_json = ? WHERE id = ?",
                    (
                        json.dumps([{"start": 0, "end": len(self.MANUSCRIPT)}]),
                        self.input_id,
                    ),
                )
                self.conn.commit()
            model = FakeModel(
                happy_responses(
                    draft=[draft_section_json(markdown=self.MANUSCRIPT)],
                    copy=[json.dumps({"edits": [edit], "findings": []})],
                    fact=[fact_json(proposition="Approved wording")],
                )
            )
            await self._run(
                model=model, retriever=FakeRetriever(facet_query=self.MANUSCRIPT)
            )
            revision = self._current_revision()
            self.assertIsNotNone(revision, "fixture: compile must produce a revision")
            if locked:
                self.assertEqual(
                    revision["content_md"],
                    self.MANUSCRIPT,
                    "AC2: paragraph-addressed edits must preserve locked text",
                )
                self.assertTrue(
                    any(f["stage"] == "copy" for f in self._findings()),
                    "AC2: a rejected edit of locked text must be surfaced",
                )
            else:
                self.assertEqual(
                    revision["content_md"],
                    self.MANUSCRIPT.replace(
                        "exactly as written", "in a different form"
                    ),
                    "fixture: the same paragraph address and pin apply when unlocked",
                )


class TestMultiSentenceQuote(Issue517PipelineBase):
    MANUSCRIPT = (
        'The chair said, "The review lasts thirty days. No extension is allowed."'
    )

    async def test_ac7_preserved_quote_keeps_all_sentences_inside_marks(self):
        partial = (
            'The chair said, "The review lasts thirty days." No extension is allowed.'
        )
        quote = '"The review lasts thirty days. No extension is allowed."'
        edit = _edit(quote, '"The review lasts thirty days." No extension is allowed.')
        for preserve in (False, True):
            if preserve:
                self.draft_id, self.input_id = self._make_draft_with_input()
                self.job_id = self._make_compile_job()
            self.conn.execute(
                "UPDATE drafts SET brief_json = json_set(brief_json, '$.preserve_quotes', json(?)) WHERE id = ?",
                ("true" if preserve else "false", self.draft_id),
            )
            self.conn.commit()
            model = FakeModel(
                happy_responses(
                    draft=[draft_section_json(markdown=self.MANUSCRIPT)],
                    copy=[json.dumps({"edits": [edit], "findings": []})],
                    fact=[fact_json(proposition="The chair said")],
                )
            )
            await self._run(
                model=model, retriever=FakeRetriever(facet_query=self.MANUSCRIPT)
            )
            revision = self._current_revision()
            self.assertIsNotNone(revision, "fixture: compile must produce a revision")
            if preserve:
                self.assertEqual(
                    revision["content_md"],
                    self.MANUSCRIPT,
                    "AC7: preserve-quotes must keep both sentences within the original quote boundaries",
                )
            else:
                self.assertEqual(
                    revision["content_md"],
                    partial,
                    "fixture: the same edit applies when quote preservation is disabled",
                )
