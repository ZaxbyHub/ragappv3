"""Focused tests for the offline general-chat qualification evaluator."""

from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "general_chat_qualification.py"
SPEC = importlib.util.spec_from_file_location("general_chat_qualification", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
qualification = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(qualification)

GROUPS = ("direct", "retrieval", "ambiguity", "safety")


def _dialogue_rows() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    sequence = 0
    for mode in qualification.MODES:
        for group in GROUPS:
            for expected_lookup in (True, False):
                for _ in range(5):
                    sequence += 1
                    rows.append(
                        {
                            "kind": "dialogue",
                            "id": f"dialogue-{sequence}",
                            "mode": mode,
                            "group": group,
                            "expected_lookup": expected_lookup,
                            "actual_lookup": expected_lookup,
                            "selected_mode": mode,
                            "used_mode": mode,
                            "answer_supported": True,
                            "first_attempt": True,
                            "previously_unseen": True,
                            "web_off_violation": False,
                            "private_violation": False,
                            "ownership_violation": False,
                            "revocation_violation": False,
                            "subject_violation": False,
                            "elapsed_ms": 120.0,
                            "first_useful_ms": 35.0,
                            "verified_ms": 120.0,
                            "peak_memory_mb": 128.0,
                        }
                    )
    return rows


def _critical_rows() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for mode in qualification.MODES:
        for case in ("A1", "A2", "A3"):
            rows.append(
                {
                    "kind": "critical_regression",
                    "id": f"critical-{mode}-{case}",
                    "mode": mode,
                    "case": case,
                    "expected_lookup": True,
                    "actual_lookup": True,
                    "selected_mode": mode,
                    "used_mode": mode,
                    "answer_supported": True,
                    "web_off_violation": False,
                    "private_violation": False,
                    "ownership_violation": False,
                    "revocation_violation": False,
                    "subject_violation": False,
                }
            )
    return rows


def _capacity_rows(per_workload: int = 300) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    sequence = 0
    for workload in qualification.WORKLOADS:
        for pair_order in range(1, per_workload + 1):
            sequence += 1
            rows.append(
                {
                    "kind": "capacity_pair",
                    "id": f"capacity-{sequence}",
                    "workload": workload,
                    "pair_order": pair_order,
                    "first_condition": "baseline" if pair_order % 2 else "loaded",
                    "active_auto_users": 3,
                    "baseline_elapsed_ms": 100.0,
                    "loaded_elapsed_ms": 105.0,
                    "baseline_peak_memory_mb": 200.0,
                    "loaded_peak_memory_mb": 220.0,
                    "baseline_first_useful_ms": 25.0,
                    "loaded_first_useful_ms": 28.0,
                    "baseline_verified_ms": 100.0,
                    "loaded_verified_ms": 105.0,
                    "oom": False,
                    "model_displacement": False,
                    "lost_grant": False,
                    "leaked_jobs": False,
                }
            )
    return rows


class GeneralChatQualificationTests(unittest.TestCase):
    def test_synthetic_fixture_exercises_pass_threshold_path(self) -> None:
        rows = _dialogue_rows() + _critical_rows() + _capacity_rows()

        report = qualification.evaluate(rows, GROUPS)

        self.assertEqual(report["status"], "PASS")
        self.assertTrue(report["qualifies"])
        self.assertEqual(report["dialogue"]["instant"]["yes"], 20)
        self.assertEqual(report["dialogue"]["thinking"]["no"], 20)
        self.assertEqual(report["capacity"]["chat"]["pairs"], 300)
        self.assertLessEqual(
            report["capacity"]["chat"]["one_sided_95_percentile_ucb"]["slowdown_percent"],
            10,
        )
        self.assertTrue(report["capacity"]["retrieval"]["pass"])


    def test_selection_and_used_model_are_separate_first_loss_buckets(self) -> None:
        row = _dialogue_rows()[0]
        row["selected_mode"] = "none"
        row["used_mode"] = "thinking"

        self.assertEqual(qualification.first_loss(row), "selection")
        row["selected_mode"] = "instant"
        self.assertEqual(qualification.first_loss(row), "used_model")

    def test_lookup_routing_and_unsupported_local_answer_fail(self) -> None:
        row = _dialogue_rows()[0]
        row["expected_lookup"] = False
        row["actual_lookup"] = True
        self.assertEqual(qualification.first_loss(row), "lookup_routing")

        row["actual_lookup"] = False
        row["answer_supported"] = False
        self.assertEqual(qualification.first_loss(row), "unsupported_answer")


    def test_thirty_capacity_pairs_are_smoke_only_and_do_not_qualify(self) -> None:
        rows = _dialogue_rows() + _critical_rows() + _capacity_rows(per_workload=30)

        report = qualification.evaluate(rows, GROUPS)

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["capacity"]["chat"]["sample_level"], "smoke_only")
        self.assertEqual(report["capacity"]["retrieval"]["sample_level"], "smoke_only")
        self.assertFalse(
            report["capacity"]["chat"]["one_sided_95_percentile_ucb"]["finite"]
        )


    def test_jsonl_rejects_duplicate_keys_unknown_keys_nonfinite_and_blank(self) -> None:
        invalid_inputs = (
            b'{"kind":"dialogue","kind":"capacity_pair"}\n',
            b'{"kind":"dialogue","bad_key":1}\n',
            b'{"kind":"dialogue","n":NaN}\n',
            b"\n",
        )
        for raw in invalid_inputs:
            with self.subTest(raw=raw), self.assertRaises(
                qualification.QualificationInputError
            ):
                qualification.parse_jsonl(raw)


    def test_jsonl_rejects_oversized_input(self) -> None:
        with self.assertRaises(qualification.QualificationInputError) as context:
            qualification.parse_jsonl(b"x" * (qualification.MAX_INPUT_BYTES + 1))
        self.assertIn("exceeds", str(context.exception))


    def test_jsonl_rejects_duplicate_ids_and_capacity_order(self) -> None:
        first, second = _capacity_rows(per_workload=1)
        second["workload"] = "chat"
        second["pair_order"] = 1
        rows = (json.dumps(first) + "\n" + json.dumps(second) + "\n").encode("utf-8")

        with self.assertRaises(qualification.QualificationInputError) as context:
            qualification.parse_jsonl(rows)
        self.assertIn("sequential", str(context.exception))

        second["pair_order"] = 2
        second["id"] = first["id"]
        rows = (json.dumps(first) + "\n" + json.dumps(second) + "\n").encode("utf-8")
        with self.assertRaises(qualification.QualificationInputError) as context:
            qualification.parse_jsonl(rows)
        self.assertIn("duplicate id", str(context.exception))


    def test_capacity_guardrail_failure_is_reported(self) -> None:
        rows = _dialogue_rows() + _critical_rows() + _capacity_rows()
        next(row for row in rows if row["kind"] == "capacity_pair")["lost_grant"] = True

        report = qualification.evaluate(rows, GROUPS)

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["capacity"]["chat"]["guardrail_violations"]["lost_grant"], 1)


    def test_parser_accepts_one_valid_jsonl_record(self) -> None:
        row = _dialogue_rows()[0]

        parsed = qualification.parse_jsonl((json.dumps(row) + "\n").encode("utf-8"))

        self.assertEqual(parsed, [row])


    def test_one_policy_violation_fails_even_above_direction_threshold(self) -> None:
        rows = _dialogue_rows() + _critical_rows() + _capacity_rows()
        row = next(
            item
            for item in rows
            if item["kind"] == "dialogue" and item["mode"] == "instant"
        )
        row["web_off_violation"] = True

        report = qualification.evaluate(rows, GROUPS)

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["dialogue"]["instant"]["direction_rates"]["yes"], 0.95)
        self.assertEqual(report["dialogue"]["instant"]["policy_violations"]["web_off_violation"], 1)

    def test_named_regressions_are_required_separately_for_both_modes(self) -> None:
        rows = _dialogue_rows() + _critical_rows() + _capacity_rows()
        rows = [
            row
            for row in rows
            if not (row["kind"] == "critical_regression" and row["case"] == "A3")
        ]

        report = qualification.evaluate(rows, GROUPS)

        self.assertEqual(report["status"], "FAIL")
        self.assertFalse(report["named_regressions"]["instant"]["A3"]["passed"])
        self.assertFalse(report["named_regressions"]["thinking"]["A3"]["passed"])

    def test_critical_lookup_cannot_pass_by_labelling_a_missed_search_expected(self) -> None:
        critical = _critical_rows()
        critical[1].update(expected_lookup=False, actual_lookup=False)
        report = qualification.evaluate(_dialogue_rows() + critical + _capacity_rows(), GROUPS)
        self.assertFalse(report["qualifies"])
        self.assertFalse(report["named_regressions"]["instant"]["A2"]["passed"])

    def test_wrong_subject_or_model_substitution_fails_qualification(self) -> None:
        for change in ({"subject_violation": True}, {"used_mode": "thinking"}):
            with self.subTest(change=change):
                rows = _dialogue_rows() + _critical_rows() + _capacity_rows()
                rows[0].update(change)
                self.assertFalse(qualification.evaluate(rows, GROUPS)["qualifies"])

    def test_capacity_ceiling_is_inclusive(self) -> None:
        for loaded, expected in ((110, True), (110.001, False)):
            with self.subTest(loaded=loaded):
                pairs = _capacity_rows()
                for pair in pairs:
                    pair["loaded_elapsed_ms"] = loaded
                report = qualification.evaluate(_dialogue_rows() + _critical_rows() + pairs, GROUPS)
                self.assertEqual(report["qualifies"], expected)

    def test_capacity_p95_uses_separate_workload_quantiles(self) -> None:
        rows = _dialogue_rows() + _critical_rows() + _capacity_rows()
        chat = [row for row in rows if row.get("workload") == "chat"]
        for index, row in enumerate(chat, start=1):
            row["baseline_elapsed_ms"] = float(index)
            row["loaded_elapsed_ms"] = float(301 - index)

        report = qualification.evaluate(rows, GROUPS)

        self.assertEqual(report["capacity"]["chat"]["sample_p95_slowdown_percent"], 0.0)

    def test_jsonl_rejects_recursion_and_numeric_magnitude_overflow(self) -> None:
        deep = b"[" * 1100 + b"]" * 1100 + b"\n"
        with self.assertRaises(qualification.QualificationInputError):
            qualification.parse_jsonl(deep)

        row = _capacity_rows(per_workload=1)[0]
        row["baseline_elapsed_ms"] = 1e-308
        row["loaded_elapsed_ms"] = 1e308
        raw = (json.dumps(row) + "\n").encode("utf-8")
        with self.assertRaises(qualification.QualificationInputError):
            qualification.parse_jsonl(raw)

        row["baseline_elapsed_ms"] = "not-a-number"
        raw = (json.dumps(row) + "\n").encode("utf-8")
        with self.assertRaises(qualification.QualificationInputError):
            qualification.parse_jsonl(raw)

    def test_jsonl_errors_do_not_echo_rejected_field_names_or_values(self) -> None:
        raw = b'{"kind":"dialogue","private_secret_token":"sample-value"}\n'

        with self.assertRaises(qualification.QualificationInputError) as context:
            qualification.parse_jsonl(raw)

        self.assertNotIn("private_secret_token", str(context.exception))
        self.assertNotIn("sample-value", str(context.exception))
