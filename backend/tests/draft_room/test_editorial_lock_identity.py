"""A locked input occurrence retains its identity through paragraph edits."""

import json

from app.services.draft_pipeline import _apply_edits, _build_context, _CompileRun
from app.services.draft_prompts import CopyEdit
from app.services.draft_store import sha256_text
from tests.draft_room.test_issue517_facts_acceptance import (
    OWNER_ID,
    Issue517PipelineBase,
)


class TestEditorialLockIdentity(Issue517PipelineBase):
    PARAGRAPH = "Same paragraph has approved wording."
    MANUSCRIPT = PARAGRAPH + "\n\n" + PARAGRAPH

    def setUp(self):
        super().setUp()
        start = self.MANUSCRIPT.rindex("approved wording")
        self.conn.execute(
            "UPDATE draft_inputs SET locked_spans_json = ? WHERE id = ?",
            (
                json.dumps([{"start": start, "end": start + len("approved wording")}]),
                self.input_id,
            ),
        )
        self.conn.commit()

    def _run_for_candidate(self, candidate):
        deps = self._deps()
        job = self.store.get_job(
            draft_id=self.draft_id,
            owner_id=OWNER_ID,
            job_id=self.job_id,
        )
        ctx = _build_context(self.conn, job, self.clock())
        run = _CompileRun(pool=self.pool, deps=deps, ctx=ctx)
        run._candidate = candidate
        return run

    def _edit(
        self, paragraph_id, paragraph, *, before="approved wording",
        after="revised wording",
    ):
        return CopyEdit(
            section_id="sec-01",
            before_excerpt=before,
            after_excerpt=after,
            category="precision",
            rationale="Edit the selected occurrence",
            semantic_change=False,
            paragraph_id=paragraph_id,
            paragraph_sha256=sha256_text(paragraph),
        )

    def _apply(self, run, edit):
        return _apply_edits(
            run._candidate,
            [edit],
            protected_spans=run._candidate_editorial_spans(),
        )

    def test_source_lock_on_second_identical_paragraph_does_not_lock_first(self):
        run = self._run_for_candidate(self.MANUSCRIPT)
        first = self._apply(run, self._edit("p1", self.PARAGRAPH))
        self.assertEqual(
            first.text,
            self.MANUSCRIPT.replace("approved wording", "revised wording", 1),
        )
        self.assertEqual(len(first.applied_edits), 1)
        self.assertFalse(first.unapplied_edits)

        second = self._apply(run, self._edit("p2", self.PARAGRAPH))
        self.assertEqual(second.text, self.MANUSCRIPT)
        self.assertFalse(second.applied_edits)
        self.assertEqual(len(second.unapplied_edits), 1)

    def test_second_lock_follows_its_unchanged_paragraph_after_first_changes(self):
        run = self._run_for_candidate(self.MANUSCRIPT)
        prefix_change = self._apply(
            run,
            self._edit(
                "p1", self.PARAGRAPH,
                before="Same paragraph", after="Changed first paragraph",
            ),
        )
        changed_first = self.PARAGRAPH.replace("Same paragraph", "Changed first paragraph")
        expected = changed_first + "\n\n" + self.PARAGRAPH
        self.assertEqual(prefix_change.text, expected)
        self.assertEqual(len(prefix_change.applied_edits), 1)
        # Both paragraphs still contain the lock's exact words. Reprojection
        # must use the unchanged paragraph's identity instead of first text.
        self.assertEqual(prefix_change.text.count("approved wording"), 2)
        run._candidate = prefix_change.text

        second = self._apply(run, self._edit("p2", self.PARAGRAPH))
        self.assertEqual(second.text, expected)
        self.assertFalse(second.applied_edits)
        self.assertEqual(len(second.unapplied_edits), 1)

        first = self._apply(run, self._edit("p1", changed_first))
        self.assertEqual(
            first.text, expected.replace("approved wording", "revised wording", 1)
        )
        self.assertEqual(len(first.applied_edits), 1)
        self.assertFalse(first.unapplied_edits)
