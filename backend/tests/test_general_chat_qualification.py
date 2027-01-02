"""Focused tests for the offline general-chat qualification evaluator."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
import os
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "general_chat_qualification.py"
SPEC = importlib.util.spec_from_file_location("general_chat_qualification", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
qualification = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(qualification)

GROUPS = ("direct", "retrieval", "ambiguity", "safety")
RUN_ID = "run-001"
BASELINE_BUILD_ID = "build-base-001"
CANDIDATE_BUILD_ID = "build-candidate-001"
MODEL_IDS = {"instant": "model-instant-001", "thinking": "model-thinking-001"}


def _manifest_row() -> dict[str, object]:
    return {
        "kind": "run_manifest",
        "id": "manifest-001",
        "run_id": RUN_ID,
        "baseline_build_id": BASELINE_BUILD_ID,
        "candidate_build_id": CANDIDATE_BUILD_ID,
        "model_ids": MODEL_IDS.copy(),
    }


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
                            "run_id": RUN_ID,
                            "build_id": CANDIDATE_BUILD_ID,
                            "mode": mode,
                            "group": group,
                            "expected_lookup": expected_lookup,
                            "actual_lookup": expected_lookup,
                            "selected_mode": mode,
                            "used_mode": mode,
                            "selected_model_id": MODEL_IDS[mode],
                            "used_model_id": MODEL_IDS[mode],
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
                    "run_id": RUN_ID,
                    "build_id": CANDIDATE_BUILD_ID,
                    "mode": mode,
                    "case": case,
                    "expected_lookup": True,
                    "actual_lookup": True,
                    "selected_mode": mode,
                    "used_mode": mode,
                    "selected_model_id": MODEL_IDS[mode],
                    "used_model_id": MODEL_IDS[mode],
                    "answer_supported": True,
                    "subjects_retained": True,
                    "time_intent": qualification.CRITICAL_TIME_INTENT[case],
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
                    "run_id": RUN_ID,
                    "baseline_build_id": BASELINE_BUILD_ID,
                    "candidate_build_id": CANDIDATE_BUILD_ID,
                    "workload": workload,
                    "pair_order": pair_order,
                    "first_condition": "baseline" if pair_order % 2 else "loaded",
                    "active_auto_users": 3,
                    "baseline_elapsed_ms": 100.0,
                    "loaded_elapsed_ms": 105.0,
                    "baseline_succeeded": True,
                    "loaded_succeeded": True,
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


def _all_rows(per_workload: int = 300) -> list[dict[str, object]]:
    return [_manifest_row()] + _dialogue_rows() + _critical_rows() + _capacity_rows(
        per_workload=per_workload
    )


def _jsonl_bytes(rows: list[dict[str, object]], line_ending: bytes = b"\n") -> bytes:
    return b"".join(
        json.dumps(row, separators=(",", ":")).encode("utf-8") + line_ending
        for row in rows
    )


class GeneralChatQualificationTests(unittest.TestCase):
    def test_synthetic_fixture_exercises_pass_threshold_path(self) -> None:
        report = qualification.evaluate(_all_rows(), GROUPS)

        self.assertEqual(report["status"], "PASS")
        self.assertTrue(report["qualifies"])
        self.assertEqual(report["identity"]["run_id"], RUN_ID)
        self.assertEqual(report["dialogue"]["instant"]["yes"], 20)
        self.assertEqual(report["dialogue"]["thinking"]["no"], 20)
        self.assertEqual(report["capacity"]["chat"]["pairs"], 300)
        self.assertTrue(report["capacity"]["retrieval"]["pass"])
        self.assertTrue(
            report["named_regressions"]["thinking"]["A3"][
                "subjects_retained_attested"
            ]
        )
        self.assertEqual(
            report["named_regressions"]["thinking"]["A3"]["time_intent_attested"],
            "six_month",
        )

    def test_selection_and_used_mode_are_separate_first_loss_buckets(self) -> None:
        row = _dialogue_rows()[0]
        row["selected_mode"] = "none"
        row["used_mode"] = "thinking"

        self.assertEqual(
            qualification.first_loss(row, MODEL_IDS["instant"]),
            "selected_mode_mismatch",
        )
        row["selected_mode"] = "instant"
        self.assertEqual(
            qualification.first_loss(row, MODEL_IDS["instant"]),
            "used_mode_mismatch",
        )

    def test_lookup_routing_and_unsupported_local_answer_fail(self) -> None:
        row = _dialogue_rows()[0]
        row["expected_lookup"] = False
        row["actual_lookup"] = True
        self.assertEqual(
            qualification.first_loss(row, MODEL_IDS["instant"]),
            "lookup_routing",
        )

        row["actual_lookup"] = False
        row["answer_supported"] = False
        self.assertEqual(
            qualification.first_loss(row, MODEL_IDS["instant"]),
            "unsupported_answer",
        )

    def test_mode_model_and_policy_failures_have_separate_reasons(self) -> None:
        rows = _all_rows()
        dialogue = next(row for row in rows if row.get("kind") == "dialogue")
        dialogue.update(
            selected_mode="thinking",
            selected_model_id="model-substituted",
            web_off_violation=True,
        )

        report = qualification.evaluate(rows, GROUPS)
        instant = report["dialogue"]["instant"]

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(instant["mode_mismatches"]["selected"], 1)
        self.assertEqual(instant["model_mismatches"]["selected"], 1)
        self.assertEqual(instant["policy_violations"]["web_off_violation"], 1)
        self.assertIn("selected_mode_mismatch", instant["first_loss_buckets"])
        self.assertTrue(any("mode mismatches" in item for item in report["failures"]))
        self.assertTrue(any("model identity mismatches" in item for item in report["failures"]))
        self.assertTrue(any("policy violations" in item for item in report["failures"]))

    def test_selected_or_used_model_substitution_alone_fails_qualification(self) -> None:
        for field in ("selected_model_id", "used_model_id"):
            with self.subTest(field=field):
                rows = _all_rows()
                dialogue = next(
                    row
                    for row in rows
                    if row.get("kind") == "dialogue" and row["mode"] == "instant"
                )
                dialogue[field] = "model-substituted"

                report = qualification.evaluate(rows, GROUPS)

                self.assertEqual(report["status"], "FAIL")
                self.assertEqual(report["dialogue"]["instant"]["model_mismatches"][
                    "selected" if field == "selected_model_id" else "used"
                ], 1)
                self.assertLess(report["dialogue"]["instant"]["direction_rates"]["yes"], 1.0)

    def test_thirty_capacity_pairs_are_smoke_only_and_do_not_qualify(self) -> None:
        report = qualification.evaluate(_all_rows(per_workload=30), GROUPS)

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["capacity"]["chat"]["sample_level"], "smoke_only")
        self.assertEqual(report["capacity"]["retrieval"]["sample_level"], "smoke_only")
        self.assertFalse(
            report["capacity"]["chat"]["one_sided_95_percentile_ucb"]["finite"]
        )

    def test_failed_capacity_request_is_reported_and_blocks_qualification(self) -> None:
        rows = _all_rows()
        pair = next(row for row in rows if row.get("kind") == "capacity_pair")
        pair["loaded_succeeded"] = False

        report = qualification.evaluate(rows, GROUPS)

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(
            report["capacity"]["chat"]["request_outcomes"]["loaded_failures"], 1
        )
        self.assertFalse(report["capacity"]["chat"]["pass"])
        self.assertTrue(any("requests failed" in item for item in report["failures"]))

    def test_named_regressions_are_required_separately_for_both_modes(self) -> None:
        rows = [
            row
            for row in _all_rows()
            if not (row.get("kind") == "critical_regression" and row["case"] == "A3")
        ]

        report = qualification.evaluate(rows, GROUPS)

        self.assertEqual(report["status"], "FAIL")
        self.assertFalse(report["named_regressions"]["instant"]["A3"]["passed"])
        self.assertFalse(report["named_regressions"]["thinking"]["A3"]["passed"])

    def test_critical_jsonl_rows_are_parsed_and_attest_subject_and_time_intent(self) -> None:
        rows = _all_rows()
        parsed = qualification.parse_jsonl(_jsonl_bytes(rows))
        parsed_critical = [
            row for row in parsed if row["kind"] == "critical_regression"
        ]

        self.assertEqual(len(parsed_critical), 6)
        report = qualification.evaluate(parsed, GROUPS)
        self.assertTrue(report["named_regressions"]["instant"]["A1"]["passed"])
        self.assertEqual(
            report["named_regressions"]["instant"]["A1"]["time_intent_attested"],
            "not_applicable",
        )

    def test_critical_subject_and_time_intent_attestations_gate_each_case(self) -> None:
        rows = _all_rows()
        critical = next(
            row
            for row in rows
            if row.get("kind") == "critical_regression"
            and row["mode"] == "instant"
            and row["case"] == "A2"
        )
        critical["subjects_retained"] = False
        critical["time_intent"] = "not_applicable"

        report = qualification.evaluate(rows, GROUPS)
        result = report["named_regressions"]["instant"]["A2"]

        self.assertFalse(result["passed"])
        self.assertIn("subjects_not_retained", result["failure_reasons"])
        self.assertIn("time_intent_not_retained", result["failure_reasons"])

    def test_run_build_mapping_must_be_coherent_and_opaque(self) -> None:
        rows = _all_rows()
        capacity = next(row for row in rows if row.get("kind") == "capacity_pair")
        capacity["baseline_build_id"] = "other-build"

        with self.assertRaises(qualification.QualificationInputError):
            qualification.parse_jsonl(_jsonl_bytes(rows))

        report = qualification.evaluate(rows, GROUPS)
        self.assertEqual(report["status"], "FAIL")
        self.assertTrue(any("build mapping" in item for item in report["failures"]))

    def test_capacity_ceiling_is_inclusive_and_reports_unrounded_margin(self) -> None:
        exact_rows = _all_rows()
        for row in exact_rows:
            if row.get("kind") == "capacity_pair":
                row["loaded_elapsed_ms"] = 110.0
        exact = qualification.evaluate(exact_rows, GROUPS)
        exact_ucb = exact["capacity"]["chat"]["one_sided_95_percentile_ucb"]
        self.assertTrue(exact["capacity"]["chat"]["pass"])
        self.assertEqual(exact_ucb["margin_to_limit_percentage_points"], 0.0)
        self.assertEqual(exact_ucb["slowdown_percent"], 10.0)

        below_rows = _all_rows()
        for row in below_rows:
            if row.get("kind") == "capacity_pair":
                row["loaded_elapsed_ms"] = math.nextafter(110.0, 0.0)
        below = qualification.evaluate(below_rows, GROUPS)
        below_ucb = below["capacity"]["chat"]["one_sided_95_percentile_ucb"]
        self.assertTrue(below["capacity"]["chat"]["pass"])
        self.assertLess(below_ucb["slowdown_percent"], 10.0)
        self.assertGreater(below_ucb["margin_to_limit_percentage_points"], 0.0)

        above_rows = _all_rows()
        above_limit = math.nextafter(110.0, math.inf)
        for row in above_rows:
            if row.get("kind") == "capacity_pair":
                row["loaded_elapsed_ms"] = above_limit
        above = qualification.evaluate(above_rows, GROUPS)
        above_ucb = above["capacity"]["chat"]["one_sided_95_percentile_ucb"]
        self.assertFalse(above["capacity"]["chat"]["pass"])
        self.assertGreater(above_ucb["slowdown_percent"], 10.0)
        self.assertLess(above_ucb["margin_to_limit_percentage_points"], 0.0)
        self.assertFalse(above_ucb["within_limit"])

    def test_timing_order_rejects_impossible_observations(self) -> None:
        dialogue = _dialogue_rows()[0]
        dialogue["first_useful_ms"] = 140.0
        dialogue_data = _jsonl_bytes([_manifest_row(), dialogue])
        with self.assertRaises(qualification.QualificationInputError) as context:
            qualification.parse_jsonl(dialogue_data)
        self.assertIn("timings must satisfy", str(context.exception))

        capacity = _capacity_rows(per_workload=1)[0]
        capacity["loaded_verified_ms"] = 106.0
        capacity_data = _jsonl_bytes([_manifest_row(), capacity])
        with self.assertRaises(qualification.QualificationInputError):
            qualification.parse_jsonl(capacity_data)

    def test_jsonl_rejects_duplicate_keys_unknown_keys_nonfinite_and_blank(self) -> None:
        manifest = _manifest_row()
        dialogue = _dialogue_rows()[0]
        valid_dialogue = json.dumps(dialogue, separators=(",", ":")).encode("utf-8")
        duplicate_key = valid_dialogue.replace(
            b'"kind":"dialogue"', b'"kind":"dialogue","kind":"dialogue"'
        )
        unknown_key_row = dialogue.copy()
        unknown_key_row["private_secret_token"] = "sample-value"
        nonfinite_row = dialogue.copy()
        nonfinite_row["elapsed_ms"] = float("nan")
        invalid_inputs = (
            _jsonl_bytes([manifest]) + duplicate_key + b"\n",
            _jsonl_bytes([manifest, unknown_key_row]),
            _jsonl_bytes([manifest])
            + json.dumps(nonfinite_row, separators=(",", ":")).encode("utf-8")
            + b"\n",
            _jsonl_bytes([manifest]) + b"\n",
        )
        for raw in invalid_inputs:
            with self.subTest(raw=raw), self.assertRaises(
                qualification.QualificationInputError
            ) as rejected:
                qualification.parse_jsonl(raw)
            self.assertNotIn("private_secret_token", str(rejected.exception))
            self.assertNotIn("sample-value", str(rejected.exception))

    def test_jsonl_rejects_oversized_input_and_pair_order(self) -> None:
        with self.assertRaises(qualification.QualificationInputError) as context:
            qualification.parse_jsonl(b"x" * (qualification.MAX_INPUT_BYTES + 1))
        self.assertIn("exceeds", str(context.exception))

        row = _capacity_rows(per_workload=1)[0]
        self.assertEqual(qualification.MAX_PAIRS_PER_WORKLOAD, 10_000)
        row["pair_order"] = qualification.MAX_PAIRS_PER_WORKLOAD + 1
        with self.assertRaises(qualification.QualificationInputError):
            qualification.parse_jsonl(_jsonl_bytes([_manifest_row(), row]))

    def test_jsonl_accepts_full_length_crlf_and_rejects_one_byte_over(self) -> None:
        raw = json.dumps(_manifest_row(), separators=(",", ":")).encode("utf-8")
        padding = qualification.MAX_LINE_BYTES - len(raw)
        full_length = b"{" + (b" " * padding) + raw[1:]
        self.assertEqual(len(full_length), qualification.MAX_LINE_BYTES)

        parsed = qualification.parse_jsonl(full_length + b"\r\n")
        self.assertEqual(parsed[0]["kind"], "run_manifest")

        oversized = b"{" + (b" " * (padding + 1)) + raw[1:] + b"\r\n"
        with self.assertRaises(qualification.QualificationInputError):
            qualification.parse_jsonl(oversized)

    def test_utf8_errors_do_not_echo_rejected_bytes_or_values(self) -> None:
        row = _dialogue_rows()[0]
        row["id"] = "caf\u00e9"
        valid_utf8 = json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.assertRaises(qualification.QualificationInputError) as valid_context:
            qualification.parse_jsonl(valid_utf8)
        self.assertNotIn("caf\u00e9", str(valid_context.exception))

        invalid_utf8 = valid_utf8.replace(b"caf\xc3\xa9", b"caf\xff")
        with self.assertRaises(qualification.QualificationInputError) as invalid_context:
            qualification.parse_jsonl(invalid_utf8)
        self.assertEqual(str(invalid_context.exception), "line 1: invalid UTF-8")

    def test_parser_accepts_valid_manifest_and_dialogue_records(self) -> None:
        rows = [_manifest_row(), _dialogue_rows()[0]]
        parsed = qualification.parse_jsonl(_jsonl_bytes(rows))

        self.assertEqual(parsed, rows)

    def test_jsonl_rejects_duplicate_ids_and_capacity_order(self) -> None:
        first, second = _capacity_rows(per_workload=1)
        second["workload"] = "chat"
        second["pair_order"] = 1
        rows = [_manifest_row(), first, second]

        with self.assertRaises(qualification.QualificationInputError) as context:
            qualification.parse_jsonl(_jsonl_bytes(rows))
        self.assertIn("sequential", str(context.exception))

        second["pair_order"] = 2
        second["id"] = first["id"]
        with self.assertRaises(qualification.QualificationInputError) as context:
            qualification.parse_jsonl(_jsonl_bytes(rows))
        self.assertIn("duplicate id", str(context.exception))

    def test_regular_file_check_rejects_directories_and_fifos(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(qualification.QualificationInputError):
                qualification._read_bounded(root)

            regular_file = root / "observations.jsonl"
            regular_file.write_bytes(b"bounded input")
            self.assertEqual(qualification._read_bounded(regular_file), b"bounded input")

            if hasattr(os, "mkfifo"):
                fifo = root / "observations.pipe"
                os.mkfifo(fifo)
                with self.assertRaises(qualification.QualificationInputError):
                    qualification._read_bounded(fifo)

    def test_cli_returns_pass_fail_and_argument_error_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "observations.jsonl"
            args = ["--input", str(input_path)]
            for group in GROUPS:
                args.extend(("--group", group))

            input_path.write_bytes(_jsonl_bytes(_all_rows()))
            passed_stdout = io.StringIO()
            with contextlib.redirect_stdout(passed_stdout):
                self.assertEqual(qualification.main(args), 0)
            self.assertEqual(json.loads(passed_stdout.getvalue())["status"], "PASS")

            failed_rows = _all_rows()
            failed_pair = next(
                row for row in failed_rows if row.get("kind") == "capacity_pair"
            )
            failed_pair["baseline_succeeded"] = False
            input_path.write_bytes(_jsonl_bytes(failed_rows))
            failed_stdout = io.StringIO()
            with contextlib.redirect_stdout(failed_stdout):
                self.assertEqual(qualification.main(args), 1)
            self.assertEqual(json.loads(failed_stdout.getvalue())["status"], "FAIL")

            invalid_groups = (
                (("direct", "direct", "ambiguity", "safety"), "exactly four distinct"),
                (("direct", "retrieval", "ambiguity"), "exactly four distinct"),
                ((*GROUPS, "extra"), "exactly four distinct"),
                (("direct", "example.invalid", "ambiguity", "safety"), "invalid group label"),
            )
            for names, message in invalid_groups:
                with self.subTest(group_count=len(names), reason=message):
                    # Argument errors take precedence over missing observations.
                    bad_groups = ["--input", str(Path(directory) / "missing.jsonl")]
                    for group in names:
                        bad_groups.extend(("--group", group))
                    output, errors = io.StringIO(), io.StringIO()
                    with (
                        contextlib.redirect_stdout(output),
                        contextlib.redirect_stderr(errors),
                        self.assertRaises(SystemExit) as error,
                    ):
                        qualification.main(bad_groups)
                    self.assertEqual(error.exception.code, 2)
                    self.assertEqual(output.getvalue(), "")
                    self.assertIn(message, errors.getvalue())
                    self.assertNotIn("example.invalid", errors.getvalue())

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                qualification.main(["--unknown-option"])
            self.assertEqual(error.exception.code, 2)

    def test_jsonl_errors_do_not_echo_rejected_field_names_or_values(self) -> None:
        raw = b'{"kind":"dialogue","private_secret_token":"sample-value"}\n'

        with self.assertRaises(qualification.QualificationInputError) as context:
            qualification.parse_jsonl(raw)

        self.assertNotIn("private_secret_token", str(context.exception))
        self.assertNotIn("sample-value", str(context.exception))


if __name__ == "__main__":
    unittest.main()
