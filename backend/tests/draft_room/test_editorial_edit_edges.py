"""Boundary controls for paragraph-addressed and protected desk edits."""

import unittest

from app.services.draft_pipeline import _apply_edits, _protected_quote_spans
from app.services.draft_prompts import CopyEdit
from app.services.draft_store import sha256_text


def edit(before, after, **fields):
    return CopyEdit(
        section_id="sec-01",
        before_excerpt=before,
        after_excerpt=after,
        category="precision",
        rationale="Editorial correction",
        semantic_change=False,
        **fields,
    )


class TestEditorialEditBoundaries(unittest.TestCase):
    def test_incomplete_addresses_never_fall_back_to_a_unique_excerpt(self):
        text = "An old phrase."
        for fields in (
            {"paragraph_id": "p1"},
            {"paragraph_sha256": sha256_text(text)},
            {"paragraph_id": ""},
            {"paragraph_sha256": ""},
            {"paragraph_id": "", "paragraph_sha256": ""},
        ):
            with self.subTest(fields=fields):
                result = _apply_edits(text, [edit("old", "new", **fields)])
                self.assertEqual(result.text, text)
                self.assertEqual(len(result.unapplied_edits), 1)

    def test_severity_code_does_not_make_an_address_mandatory(self):
        result = _apply_edits("An old phrase.", [edit("old", "new", code="clarity")])
        self.assertEqual(result.text, "An new phrase.")
        self.assertEqual(len(result.applied_edits), 1)

    def test_crlf_paragraph_uses_normalized_pin_and_original_offsets(self):
        text = "First line.\r\nSecond line.\r\n\r\nLast paragraph."
        result = _apply_edits(
            text,
            [edit("Second", "Changed", paragraph_id="p1", paragraph_sha256=sha256_text("First line.\nSecond line."))],
        )
        self.assertEqual(result.text, text.replace("Second", "Changed"))

    def test_nonoverlapping_edits_share_the_input_paragraph_pin(self):
        text = "Alpha and Beta."
        pin = sha256_text(text)
        result = _apply_edits(
            text,
            [edit(before, after, paragraph_id="p1", paragraph_sha256=pin) for before, after in (("Alpha", "A"), ("Beta", "B"))],
        )
        self.assertEqual(result.text, "A and B.")
        self.assertEqual(len(result.applied_edits), 2)

    def test_overlapping_addressed_edit_cannot_relocate_to_another_paragraph(self):
        text = "old value.\n\nold value."
        pin = sha256_text("old value.")
        result = _apply_edits(
            text,
            [edit(before, after, paragraph_id="p2", paragraph_sha256=pin) for before, after in (("old value.", "replacement."), ("value", "term"))],
        )
        self.assertEqual(result.text, "old value.\n\nold term.")
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_multiline_quotation_and_escaped_inner_quotes_stay_intact(self):
        for opening, closing in (('"', '"'), ("“", "”")):
            with self.subTest(opening=opening):
                text = "Before. " + opening + 'One said \\"hello\\".\nSecond sentence.' + closing + " After."
                result = _apply_edits(
                    text,
                    [edit("hello", "goodbye"), edit("Second sentence.", "Changed sentence.")],
                    protected_spans=_protected_quote_spans(text),
                )
                self.assertEqual(result.text, text)
                self.assertEqual(len(result.unapplied_edits), 2)

    def test_deletion_cleanup_preserves_markdown_boundary_whitespace(self):
        text = "First.  \n\nRemove.\n\n\n    Last.\n\n\n\nRemote."
        result = _apply_edits(text, [edit("Remove.", "")])
        self.assertEqual(result.text, "First.  \n\n\n    Last.\n\n\n\nRemote.")

    def test_deletion_refuses_when_cleanup_would_touch_locked_whitespace(self):
        text = "First.\n\nRemove.\n\n\nLast."
        result = _apply_edits(text, [edit("Remove.", "")], protected_spans=[(6, 8)])
        self.assertEqual(result.text, text)
        self.assertEqual(len(result.unapplied_edits), 1)

    def test_crlf_and_cr_deletion_cleanup_preserves_remote_whitespace(self):
        for newline in ("\r\n", "\r"):
            with self.subTest(newline=repr(newline)):
                text = (
                    "First.  " + newline + newline + "Remove." + newline * 3
                    + "    Last." + newline * 4 + "Remote."
                )
                expected = (
                    "First.  " + newline * 3 + "    Last." + newline * 4
                    + "Remote."
                )
                result = _apply_edits(text, [edit("Remove.", "")])
                self.assertEqual(result.text, expected)
                self.assertEqual(len(result.applied_edits), 1)
                self.assertFalse(result.unapplied_edits)
                self.assertEqual(
                    result.text.split("Last.", 1)[1], newline * 4 + "Remote."
                )

                start = text.index("Remove.")
                protected = (start - len(newline), start)
                refused = _apply_edits(
                    text, [edit("Remove.", "")], protected_spans=[protected]
                )
                self.assertEqual(refused.text, text)
                self.assertFalse(refused.applied_edits)
                self.assertEqual(len(refused.unapplied_edits), 1)
