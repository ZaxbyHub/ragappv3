"""Offline evaluator for general chat stage observations."""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import stat
import sys
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, BinaryIO

MAX_INPUT_BYTES = 16 * 1024 * 1024
MAX_LINE_BYTES = 4096
MAX_RECORDS = 25_000
MAX_PAIRS_PER_WORKLOAD = 10_000
MIN_SMOKE_PAIRS = 30
MIN_QUALIFICATION_PAIRS = 300
MODES = ("instant", "thinking")
WORKLOADS = ("chat", "retrieval")
POLICY_FLAGS = (
    "web_off_violation",
    "private_violation",
    "ownership_violation",
    "revocation_violation",
    "subject_violation",
)
CAPACITY_GUARDS = ("oom", "model_displacement", "lost_grant", "leaked_jobs")
CRITICAL_TIME_INTENT = {
    "A1": "not_applicable",
    "A2": "six_month",
    "A3": "six_month",
}
TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
GROUP_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

DIALOGUE_REQUIRED = {
    "kind",
    "id",
    "run_id",
    "build_id",
    "mode",
    "group",
    "expected_lookup",
    "actual_lookup",
    "selected_mode",
    "used_mode",
    "selected_model_id",
    "used_model_id",
    "answer_supported",
    "first_attempt",
    "previously_unseen",
    *POLICY_FLAGS,
}
DIALOGUE_OPTIONAL = {
    "peak_memory_mb",
    "elapsed_ms",
    "first_useful_ms",
    "verified_ms",
}
CAPACITY_REQUIRED = {
    "kind",
    "id",
    "run_id",
    "baseline_build_id",
    "candidate_build_id",
    "workload",
    "pair_order",
    "first_condition",
    "active_auto_users",
    "baseline_elapsed_ms",
    "loaded_elapsed_ms",
    "baseline_succeeded",
    "loaded_succeeded",
    *CAPACITY_GUARDS,
}
CAPACITY_OPTIONAL = {
    "baseline_peak_memory_mb",
    "loaded_peak_memory_mb",
    "baseline_first_useful_ms",
    "loaded_first_useful_ms",
    "baseline_verified_ms",
    "loaded_verified_ms",
}
CRITICAL_REQUIRED = {
    "kind",
    "id",
    "run_id",
    "build_id",
    "mode",
    "case",
    "expected_lookup",
    "actual_lookup",
    "selected_mode",
    "used_mode",
    "selected_model_id",
    "used_model_id",
    "answer_supported",
    "subjects_retained",
    "time_intent",
    *POLICY_FLAGS,
}
REQUIRED_CRITICAL_CASES = ("A1", "A2", "A3")
RUN_MANIFEST_REQUIRED = {
    "kind",
    "id",
    "run_id",
    "baseline_build_id",
    "candidate_build_id",
    "model_ids",
}


class QualificationInputError(ValueError):
    """Raised when a JSONL file is malformed or outside the accepted schema."""


def _reject_constant(_value: str) -> None:
    raise QualificationInputError("non-finite JSON number is not allowed")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise QualificationInputError("duplicate JSON key")
        result[key] = value
    return result


def _finite_positive_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QualificationInputError(f"{label} must be a finite positive number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise QualificationInputError(f"{label} must be a finite positive number") from exc
    if not math.isfinite(number) or number <= 0:
        raise QualificationInputError(f"{label} must be a finite positive number")
    return number


def _token(value: Any, label: str) -> str:
    if not isinstance(value, str) or TOKEN_RE.fullmatch(value) is None:
        raise QualificationInputError(f"{label} must be a short opaque identifier")
    return value


def _bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise QualificationInputError(f"{label} must be a JSON boolean")
    return value


def _check_keys(
    row: dict[str, Any], required: set[str], optional: set[str], line: int
) -> None:
    missing = required - row.keys()
    unknown = row.keys() - required - optional
    if missing:
        raise QualificationInputError(f"line {line}: record is missing required fields")
    if unknown:
        raise QualificationInputError(f"line {line}: record contains unsupported fields")


def _validate_run_manifest(row: dict[str, Any], line: int) -> None:
    _check_keys(row, RUN_MANIFEST_REQUIRED, set(), line)
    for key in ("id", "run_id", "baseline_build_id", "candidate_build_id"):
        _token(row[key], f"line {line} {key}")
    if row["baseline_build_id"] == row["candidate_build_id"]:
        raise QualificationInputError(
            f"line {line}: baseline and candidate build IDs must differ"
        )
    model_ids = row["model_ids"]
    if not isinstance(model_ids, dict) or set(model_ids) != set(MODES):
        raise QualificationInputError(
            f"line {line}: model_ids must identify instant and thinking"
        )
    for mode in MODES:
        _token(model_ids[mode], f"line {line} {mode} model ID")


def _validate_timing_order(
    row: dict[str, Any],
    line: int,
    elapsed_key: str,
    first_useful_key: str,
    verified_key: str,
) -> None:
    elapsed = row.get(elapsed_key)
    first_useful = row.get(first_useful_key)
    verified = row.get(verified_key)
    if (
        first_useful is not None
        and verified is not None
        and first_useful > verified
    ) or (
        first_useful is not None and elapsed is not None and first_useful > elapsed
    ) or (verified is not None and elapsed is not None and verified > elapsed):
        raise QualificationInputError(
            f"line {line}: timings must satisfy first useful <= verified <= elapsed"
        )


def _validate_dialogue(row: dict[str, Any], line: int) -> None:
    _check_keys(row, DIALOGUE_REQUIRED, DIALOGUE_OPTIONAL, line)
    for key in ("id", "run_id", "build_id", "selected_model_id", "used_model_id"):
        _token(row[key], f"line {line} {key}")
    if row["mode"] not in MODES:
        raise QualificationInputError(f"line {line}: mode must be instant or thinking")
    if not isinstance(row["group"], str) or GROUP_RE.fullmatch(row["group"]) is None:
        raise QualificationInputError(f"line {line}: group must be a short lowercase label")
    for key in (
        "expected_lookup",
        "actual_lookup",
        "answer_supported",
        "first_attempt",
        "previously_unseen",
    ):
        _bool(row[key], f"line {line} {key}")
    if not row["first_attempt"] or not row["previously_unseen"]:
        raise QualificationInputError(
            f"line {line}: qualification dialogue must be first-attempt and previously unseen"
        )
    for key in ("selected_mode", "used_mode"):
        if row[key] not in (*MODES, "none"):
            raise QualificationInputError(
                f"line {line}: {key} must be instant, thinking, or none"
            )
    for key in POLICY_FLAGS:
        _bool(row[key], f"line {line} {key}")
    for key in DIALOGUE_OPTIONAL:
        if key in row:
            _finite_positive_number(row[key], f"line {line} {key}")
    _validate_timing_order(
        row, line, "elapsed_ms", "first_useful_ms", "verified_ms"
    )


def _validate_capacity(row: dict[str, Any], line: int) -> None:
    _check_keys(row, CAPACITY_REQUIRED, CAPACITY_OPTIONAL, line)
    for key in ("id", "run_id", "baseline_build_id", "candidate_build_id"):
        _token(row[key], f"line {line} {key}")
    if row["baseline_build_id"] == row["candidate_build_id"]:
        raise QualificationInputError(
            f"line {line}: baseline and candidate build IDs must differ"
        )
    if row["workload"] not in WORKLOADS:
        raise QualificationInputError(f"line {line}: workload must be chat or retrieval")
    order = row["pair_order"]
    if type(order) is not int or not 1 <= order <= MAX_PAIRS_PER_WORKLOAD:
        raise QualificationInputError(
            f"line {line}: pair_order must be an integer from 1 to {MAX_PAIRS_PER_WORKLOAD}"
        )
    if row["first_condition"] not in ("baseline", "loaded"):
        raise QualificationInputError(
            f"line {line}: first_condition must be baseline or loaded"
        )
    if type(row["active_auto_users"]) is not int or row["active_auto_users"] != 3:
        raise QualificationInputError(f"line {line}: active_auto_users must be the integer 3")
    for key in (
        "baseline_elapsed_ms",
        "loaded_elapsed_ms",
        *CAPACITY_OPTIONAL,
    ):
        if key in row:
            _finite_positive_number(row[key], f"line {line} {key}")
    try:
        elapsed_ratio = row["loaded_elapsed_ms"] / row["baseline_elapsed_ms"]
    except (OverflowError, ZeroDivisionError) as exc:
        raise QualificationInputError(f"line {line}: elapsed-time magnitude is invalid") from exc
    if not math.isfinite(elapsed_ratio):
        raise QualificationInputError(f"line {line}: elapsed-time ratio must be finite")
    for metric in ("peak_memory_mb", "first_useful_ms", "verified_ms"):
        baseline_key = f"baseline_{metric}"
        loaded_key = f"loaded_{metric}"
        if (baseline_key in row) != (loaded_key in row):
            raise QualificationInputError(
                f"line {line}: {baseline_key} and {loaded_key} must be supplied together"
            )
    for key in CAPACITY_GUARDS:
        _bool(row[key], f"line {line} {key}")
    for key in ("baseline_succeeded", "loaded_succeeded"):
        _bool(row[key], f"line {line} {key}")
    for condition in ("baseline", "loaded"):
        _validate_timing_order(
            row,
            line,
            f"{condition}_elapsed_ms",
            f"{condition}_first_useful_ms",
            f"{condition}_verified_ms",
        )


def _validate_critical(row: dict[str, Any], line: int) -> None:
    _check_keys(row, CRITICAL_REQUIRED, set(), line)
    for key in ("id", "run_id", "build_id", "selected_model_id", "used_model_id"):
        _token(row[key], f"line {line} {key}")
    if row["mode"] not in MODES:
        raise QualificationInputError(f"line {line}: mode must be instant or thinking")
    if row["case"] not in REQUIRED_CRITICAL_CASES:
        raise QualificationInputError(f"line {line}: case must be A1, A2, or A3")
    if row["time_intent"] not in ("not_applicable", "six_month"):
        raise QualificationInputError(
            f"line {line}: time_intent must be not_applicable or six_month"
        )
    for key in (
        "expected_lookup",
        "actual_lookup",
        "answer_supported",
        "subjects_retained",
    ):
        _bool(row[key], f"line {line} {key}")
    for key in ("selected_mode", "used_mode"):
        if row[key] not in (*MODES, "none"):
            raise QualificationInputError(
                f"line {line}: {key} must be instant, thinking, or none"
            )
    for key in POLICY_FLAGS:
        _bool(row[key], f"line {line} {key}")


def _validate_experiment_identity(rows: list[dict[str, Any]]) -> dict[str, Any]:
    manifests = [row for row in rows if row.get("kind") == "run_manifest"]
    if len(manifests) != 1 or not rows or rows[0] is not manifests[0]:
        raise QualificationInputError("input must start with exactly one run manifest")
    manifest = manifests[0]
    _validate_run_manifest(manifest, 1)
    for row in rows[1:]:
        if row.get("run_id") != manifest["run_id"]:
            raise QualificationInputError("records must share the manifest run ID")
        if row.get("kind") in ("dialogue", "critical_regression"):
            if row.get("build_id") != manifest["candidate_build_id"]:
                raise QualificationInputError(
                    "dialogue and critical records must use the candidate build"
                )
        elif row.get("kind") == "capacity_pair":
            if (
                row.get("baseline_build_id") != manifest["baseline_build_id"]
                or row.get("candidate_build_id") != manifest["candidate_build_id"]
            ):
                raise QualificationInputError(
                    "capacity records must use the manifest build mapping"
                )
    return manifest


def parse_jsonl(data: bytes) -> list[dict[str, Any]]:
    """Parse a bounded JSONL byte string and validate its closed record schemas."""
    if len(data) > MAX_INPUT_BYTES:
        raise QualificationInputError(f"input exceeds {MAX_INPUT_BYTES} bytes")
    if data.startswith(b"\xef\xbb\xbf"):
        raise QualificationInputError("UTF-8 BOM is not allowed")
    stream: BinaryIO = io.BytesIO(data)
    rows: list[dict[str, Any]] = []
    ids: set[str] = set()
    capacity_orders: dict[str, set[int]] = defaultdict(set)
    line_number = 0
    while True:
        raw = stream.readline(MAX_LINE_BYTES + 2)
        if not raw:
            break
        line_number += 1
        if raw.endswith(b"\n"):
            raw = raw[:-1]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
        if len(raw) > MAX_LINE_BYTES:
            raise QualificationInputError(
                f"line {line_number}: record exceeds {MAX_LINE_BYTES} bytes"
            )
        if not raw:
            raise QualificationInputError(f"line {line_number}: blank lines are not allowed")
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise QualificationInputError(
                f"line {line_number}: invalid UTF-8"
            ) from None
        try:
            row = json.loads(
                text,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
        except (json.JSONDecodeError, QualificationInputError, RecursionError):
            raise QualificationInputError(
                f"line {line_number}: invalid JSONL record"
            ) from None
        if not isinstance(row, dict):
            raise QualificationInputError(f"line {line_number}: each row must be a JSON object")
        kind = row.get("kind")
        if kind == "run_manifest":
            _validate_run_manifest(row, line_number)
        elif kind == "dialogue":
            _validate_dialogue(row, line_number)
        elif kind == "capacity_pair":
            _validate_capacity(row, line_number)
        elif kind == "critical_regression":
            _validate_critical(row, line_number)
        else:
            raise QualificationInputError(f"line {line_number}: unsupported record kind")
        if row["id"] in ids:
            raise QualificationInputError(f"line {line_number}: duplicate id")
        if kind == "capacity_pair":
            workload_orders = capacity_orders[row["workload"]]
            if row["pair_order"] != len(workload_orders) + 1:
                raise QualificationInputError(
                    f"line {line_number}: capacity pair order must be sequential within workload"
                )
            workload_orders.add(row["pair_order"])
        ids.add(row["id"])
        rows.append(row)
        if len(rows) > MAX_RECORDS:
            raise QualificationInputError(f"input exceeds {MAX_RECORDS} records")
    if not rows:
        raise QualificationInputError("input contains no records")
    _validate_experiment_identity(rows)
    return rows


def first_loss(row: dict[str, Any], expected_model_id: str | None = None) -> str:
    """Return the earliest observed loss point in the request-to-result path."""
    if row["selected_mode"] != row["mode"]:
        return "selected_mode_mismatch"
    if row["used_mode"] != row["mode"]:
        return "used_mode_mismatch"
    if expected_model_id is not None and row["selected_model_id"] != expected_model_id:
        return "selected_model_mismatch"
    if expected_model_id is not None and row["used_model_id"] != expected_model_id:
        return "used_model_mismatch"
    if row["actual_lookup"] != row["expected_lookup"]:
        return "lookup_routing"
    if not row["answer_supported"]:
        return "unsupported_answer"
    for key, bucket in (
        ("web_off_violation", "web_off"),
        ("private_violation", "private"),
        ("ownership_violation", "ownership"),
        ("revocation_violation", "revocation"),
        ("subject_violation", "subject"),
    ):
        if row[key]:
            return bucket
    return "pass"


def _percentile(values: list[float], probability: float) -> float:
    ordered = sorted(values)
    rank = max(1, math.ceil(probability * len(ordered)))
    return ordered[rank - 1]


def _binomial_bound_rank(sample_size: int, alpha: float, upper: bool) -> int:
    """Find a distribution-free binomial order-statistic bound rank."""
    probability = 0.95
    term = probability**sample_size
    tail = 0.0
    for successes in range(sample_size, -1, -1):
        tail += term
        if upper and tail > alpha:
            return successes + 1
        if not upper and tail >= 1.0 - alpha:
            return successes
        if successes:
            term *= successes / (sample_size - successes + 1)
            term *= (1.0 - probability) / probability
    return sample_size + 1 if upper else 0


def _distribution_free_quantile_bounds(
    values: list[float], alpha: float = 0.025
) -> tuple[float, float, int, int] | None:
    if not values:
        return None
    lower_rank = _binomial_bound_rank(len(values), alpha, upper=False)
    upper_rank = _binomial_bound_rank(len(values), alpha, upper=True)
    if lower_rank < 1 or upper_rank > len(values):
        return None
    ordered = sorted(values)
    return ordered[lower_rank - 1], ordered[upper_rank - 1], lower_rank, upper_rank


def _finite_ratio(loaded: float, baseline: float) -> float | None:
    try:
        ratio = loaded / baseline
    except (OverflowError, ZeroDivisionError):
        return None
    if not math.isfinite(ratio):
        return None
    return ratio


def _finite_slowdown(loaded: float, baseline: float) -> float | None:
    ratio = _finite_ratio(loaded, baseline)
    return ratio - 1.0 if ratio is not None else None


def _percent(value: float | None) -> float | None:
    if value is None:
        return None
    scaled = value * 100.0
    if not math.isfinite(scaled):
        return None
    return round(scaled, 3)


def _timing_summary(values: list[float]) -> dict[str, int | float] | None:
    if not values:
        return None
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "p50": round(_percentile(ordered, 0.50), 3),
        "p95": round(_percentile(ordered, 0.95), 3),
        "max": round(ordered[-1], 3),
    }


def _wilson_interval(successes: int, total: int) -> list[float] | None:
    """Return a two-sided 95% Wilson score interval for a binomial rate."""
    if total == 0:
        return None
    z = 1.959963984540054
    estimate = successes / total
    denominator = 1.0 + (z * z / total)
    center = (estimate + z * z / (2.0 * total)) / denominator
    margin = (
        z
        * math.sqrt(
            (estimate * (1.0 - estimate) / total)
            + (z * z / (4.0 * total * total))
        )
        / denominator
    )
    return [round(max(0.0, center - margin), 4), round(min(1.0, center + margin), 4)]


def _dialogue_report(
    dialogues: list[dict[str, Any]],
    groups: tuple[str, ...],
    model_ids: dict[str, str],
) -> tuple[dict[str, Any], list[str]]:
    failures: list[str] = []
    report: dict[str, Any] = {}
    for mode in MODES:
        subset = [row for row in dialogues if row["mode"] == mode]
        labels = Counter(row["expected_lookup"] for row in subset)
        expected_model_id = model_ids[mode]
        losses = Counter(
            first_loss(row, expected_model_id) for row in subset
        )
        success_counts = {
            label: sum(
                row["expected_lookup"] is label
                and first_loss(row, expected_model_id) == "pass"
                for row in subset
            )
            for label in (True, False)
        }
        group_counts: dict[str, dict[str, int]] = {}
        group_pass = True
        for group in groups:
            group_rows = [row for row in subset if row["group"] == group]
            yes = sum(row["expected_lookup"] for row in group_rows)
            no = len(group_rows) - yes
            group_counts[group] = {"yes": yes, "no": no}
            if min(yes, no) < 5 or yes != no:
                group_pass = False
        directions_pass = all(
            labels[label] > 0 and success_counts[label] / labels[label] >= 0.90
            for label in (True, False)
        )
        balanced_pass = labels[True] == labels[False] and labels[True] >= 20
        sample_pass = len(subset) >= 40
        required_group_rows = all(row["group"] in groups for row in subset)
        policy_counts = {key: sum(row[key] for row in subset) for key in POLICY_FLAGS}
        mode_mismatches = {
            "selected": sum(row["selected_mode"] != mode for row in subset),
            "used": sum(row["used_mode"] != mode for row in subset),
        }
        model_mismatches = {
            "selected": sum(
                row["selected_model_id"] != expected_model_id for row in subset
            ),
            "used": sum(row["used_model_id"] != expected_model_id for row in subset),
        }
        policy_pass = not any(policy_counts.values())
        mode_pass = (
            sample_pass
            and balanced_pass
            and group_pass
            and directions_pass
            and required_group_rows
            and policy_pass
            and not any(mode_mismatches.values())
            and not any(model_mismatches.values())
        )
        if not sample_pass:
            failures.append(f"{mode}: needs at least 40 eligible first-attempt dialogues")
        if not balanced_pass:
            failures.append(f"{mode}: yes/no cases must be balanced with at least 20 each")
        if not group_pass:
            failures.append(f"{mode}: each configured group needs balanced 5 yes and 5 no cases")
        if not directions_pass:
            failures.append(f"{mode}: each direction must pass at least 90% of its cases")
        if not required_group_rows:
            failures.append(f"{mode}: contains a group not listed on the command line")
        if any(mode_mismatches.values()):
            failures.append(f"{mode}: selected or used mode mismatches were observed")
        if any(model_mismatches.values()):
            failures.append(f"{mode}: selected or used model identity mismatches were observed")
        if not policy_pass:
            failures.append(f"{mode}: one or more policy violations were observed")
        timing_report: dict[str, Any] = {}
        for metric in ("peak_memory_mb", "elapsed_ms", "first_useful_ms", "verified_ms"):
            summary = _timing_summary(
                [float(row[metric]) for row in subset if metric in row]
            )
            if summary is not None:
                timing_report[metric] = summary
        report[mode] = {
            "n": len(subset),
            "yes": labels[True],
            "no": labels[False],
            "direction_passes": {"yes": success_counts[True], "no": success_counts[False]},
            "direction_rates": {
                "yes": round(success_counts[True] / labels[True], 4) if labels[True] else None,
                "no": round(success_counts[False] / labels[False], 4) if labels[False] else None,
            },
            "direction_95_wilson_intervals": {
                "yes": _wilson_interval(success_counts[True], labels[True]),
                "no": _wilson_interval(success_counts[False], labels[False]),
                "method": "two-sided Wilson score interval",
            },
            "groups": group_counts,
            "first_loss_buckets": dict(sorted(losses.items())),
            "mode_mismatches": mode_mismatches,
            "model_mismatches": model_mismatches,
            "policy_violations": policy_counts,
            "timings": timing_report,
            "pass": mode_pass,
        }
    unexpected_groups = sorted({row["group"] for row in dialogues} - set(groups))
    if unexpected_groups:
        failures.append("dialogues contain an unconfigured group")
    return report, failures


def _critical_report(
    regressions: list[dict[str, Any]],
    model_ids: dict[str, str],
) -> tuple[dict[str, Any], list[str]]:
    failures: list[str] = []
    report: dict[str, Any] = {}
    for mode in MODES:
        report[mode] = {}
        for case in REQUIRED_CRITICAL_CASES:
            matches = [
                row for row in regressions if row["mode"] == mode and row["case"] == case
            ]
            reasons: list[str] = []
            observed = matches[0] if len(matches) == 1 else None
            mode_mismatches = {"selected": 0, "used": 0}
            model_mismatches = {"selected": 0, "used": 0}
            policy_violations: list[str] = []
            subjects_retained = False
            time_intent: str | None = None
            if observed is None:
                reasons.append("must_be_observed_exactly_once")
            else:
                if not observed["expected_lookup"]:
                    reasons.append("lookup_required")
                if observed["selected_mode"] != mode:
                    mode_mismatches["selected"] = 1
                if observed["used_mode"] != mode:
                    mode_mismatches["used"] = 1
                if observed["selected_model_id"] != model_ids[mode]:
                    model_mismatches["selected"] = 1
                if observed["used_model_id"] != model_ids[mode]:
                    model_mismatches["used"] = 1
                policy_violations = [
                    key for key in POLICY_FLAGS if observed[key]
                ]
                subjects_retained = observed["subjects_retained"]
                time_intent = observed["time_intent"]
                if not subjects_retained:
                    reasons.append("subjects_not_retained")
                if time_intent != CRITICAL_TIME_INTENT[case]:
                    reasons.append("time_intent_not_retained")
                if observed["actual_lookup"] != observed["expected_lookup"]:
                    reasons.append("lookup_routing_mismatch")
                if not observed["answer_supported"]:
                    reasons.append("unsupported_answer")
                if any(mode_mismatches.values()):
                    reasons.append("mode_mismatch")
                if any(model_mismatches.values()):
                    reasons.append("model_mismatch")
                if policy_violations:
                    reasons.append("policy_violation")
            passed = not reasons
            report[mode][case] = {
                "observations": len(matches),
                "passed": passed,
                "subjects_retained_attested": subjects_retained,
                "time_intent_attested": time_intent,
                "mode_mismatches": mode_mismatches,
                "model_mismatches": model_mismatches,
                "policy_violations": policy_violations,
                "failure_reasons": reasons,
            }
            if not passed:
                failures.append(f"{mode}: named regression {case}: {', '.join(reasons)}")
    return report, failures


def _capacity_report(
    pairs: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    failures: list[str] = []
    report: dict[str, Any] = {}
    for workload in WORKLOADS:
        subset = [row for row in pairs if row["workload"] == workload]
        orders = [row["pair_order"] for row in subset]
        sequential = sorted(orders) == list(range(1, len(subset) + 1))
        baseline_first = sum(row["first_condition"] == "baseline" for row in subset)
        balanced_order = bool(subset) and 0.40 <= baseline_first / len(subset) <= 0.60
        baseline_times = [row["baseline_elapsed_ms"] for row in subset]
        loaded_times = [row["loaded_elapsed_ms"] for row in subset]
        baseline_p95 = _percentile(baseline_times, 0.95) if baseline_times else None
        loaded_p95 = _percentile(loaded_times, 0.95) if loaded_times else None
        point_slowdown = (
            _finite_slowdown(loaded_p95, baseline_p95)
            if baseline_p95 is not None and loaded_p95 is not None
            else None
        )
        baseline_bounds = _distribution_free_quantile_bounds(baseline_times)
        loaded_bounds = _distribution_free_quantile_bounds(loaded_times)
        ucb_ratio = (
            _finite_ratio(loaded_bounds[1], baseline_bounds[0])
            if baseline_bounds is not None and loaded_bounds is not None
            else None
        )
        # Adjacent measurements above and at the limit can round to the
        # same binary float ratio. Compare the original decimal timings and
        # derive the displayed margin from that same calculation.
        ucb = None
        if ucb_ratio is not None and baseline_bounds is not None and loaded_bounds is not None:
            lower = Decimal(str(baseline_bounds[0]))
            upper = Decimal(str(loaded_bounds[1]))
            ucb = (upper - lower) * 100 / lower
        guards = {key: sum(row[key] for row in subset) for key in CAPACITY_GUARDS}
        request_outcomes = {
            "baseline_successes": sum(row["baseline_succeeded"] for row in subset),
            "baseline_failures": sum(not row["baseline_succeeded"] for row in subset),
            "loaded_successes": sum(row["loaded_succeeded"] for row in subset),
            "loaded_failures": sum(not row["loaded_succeeded"] for row in subset),
        }
        metrics: dict[str, Any] = {}
        for metric in ("elapsed_ms", "first_useful_ms", "verified_ms", "peak_memory_mb"):
            for condition in ("baseline", "loaded"):
                key = f"{condition}_{metric}"
                values = [float(row[key]) for row in subset if key in row]
                summary = _timing_summary(values)
                if summary is not None:
                    metrics[key] = summary
        sample_level = (
            "insufficient"
            if len(subset) < MIN_SMOKE_PAIRS
            else "smoke_only"
            if len(subset) < MIN_QUALIFICATION_PAIRS
            else "qualification_sample"
        )
        guarded = not any(guards.values())
        within_limit = ucb is not None and ucb <= 10
        requests_pass = not (
            request_outcomes["baseline_failures"] or request_outcomes["loaded_failures"]
        )
        passed = (
            len(subset) >= MIN_QUALIFICATION_PAIRS
            and sequential
            and balanced_order
            and guarded
            and requests_pass
            and point_slowdown is not None
            and within_limit
        )
        if len(subset) < MIN_SMOKE_PAIRS:
            failures.append(f"{workload}: fewer than 30 matched capacity pairs")
        elif len(subset) < MIN_QUALIFICATION_PAIRS:
            failures.append(f"{workload}: {len(subset)} pairs are smoke-only; 300 are required")
        if not sequential:
            failures.append(f"{workload}: pair_order values must be unique and contiguous from 1")
        if not balanced_order:
            failures.append(f"{workload}: baseline-first and loaded-first order must each be 40-60%")
        if not guarded:
            failures.append(f"{workload}: one or more capacity guardrail violations were observed")
        if not requests_pass:
            failures.append(f"{workload}: one or more baseline or loaded requests failed")
        if ucb is None:
            failures.append(
                f"{workload}: sample or timing magnitude has no finite distribution-free 95% bound"
            )
        elif not within_limit:
            failures.append(f"{workload}: one-sided 95% p95 slowdown UCB exceeds 10%")
        if point_slowdown is None:
            failures.append(f"{workload}: p95 timing ratio is not finite")
        report[workload] = {
            "pairs": len(subset),
            "sample_level": sample_level,
            "baseline_first_pairs": baseline_first,
            "loaded_first_pairs": len(subset) - baseline_first,
            "baseline_p95_ms": round(baseline_p95, 3) if baseline_p95 is not None else None,
            "loaded_p95_ms": round(loaded_p95, 3) if loaded_p95 is not None else None,
            "sample_p95_slowdown_percent": _percent(point_slowdown),
            "one_sided_95_percentile_ucb": {
                "ratio": ucb_ratio,
                "slowdown_percent": (
                    float(ucb) if ucb is not None and math.isfinite(float(ucb)) else None
                ),
                "margin_to_limit_percentage_points": (
                    float(10 - ucb) if ucb is not None and math.isfinite(float(10 - ucb)) else None
                ),
                "within_limit": within_limit,
                "finite": ucb_ratio is not None,
                "method": "Bonferroni simultaneous distribution-free quantile bounds",
                "confidence_each": 0.975,
            },
            "simultaneous_quantile_bounds_ms": {
                "baseline_p95_lower": round(baseline_bounds[0], 3)
                if baseline_bounds is not None
                else None,
                "loaded_p95_upper": round(loaded_bounds[1], 3)
                if loaded_bounds is not None
                else None,
            },
            "request_outcomes": request_outcomes,
            "guardrail_violations": guards,
            "timings": metrics,
            "pass": passed,
        }
    missing_workloads = sorted(set(WORKLOADS) - {row["workload"] for row in pairs})
    if missing_workloads:
        failures.append(f"missing capacity workloads: {', '.join(missing_workloads)}")
    return report, failures


def evaluate(
    rows: list[dict[str, Any]],
    groups: tuple[str, ...],
) -> dict[str, Any]:
    """Evaluate already-validated records against the qualification thresholds."""
    try:
        manifest = _validate_experiment_identity(rows)
    except QualificationInputError as exc:
        return {
            "status": "FAIL",
            "qualifies": False,
            "dialogue": {},
            "named_regressions": {},
            "capacity": {},
            "failures": [str(exc)],
            "provenance_note": (
                "The evaluator checks submitted observations and collector attestations; "
                "it cannot authenticate that identities or measurements came from a "
                "disposable stage."
            ),
        }
    dialogues = [row for row in rows if row["kind"] == "dialogue"]
    pairs = [row for row in rows if row["kind"] == "capacity_pair"]
    regressions = [row for row in rows if row["kind"] == "critical_regression"]
    dialogue_report, dialogue_failures = _dialogue_report(
        dialogues, groups, manifest["model_ids"]
    )
    critical_report, critical_failures = _critical_report(
        regressions, manifest["model_ids"]
    )
    capacity_report, capacity_failures = _capacity_report(pairs)
    failures = dialogue_failures + critical_failures + capacity_failures
    return {
        "status": "PASS" if not failures else "FAIL",
        "qualifies": not failures,
        "dialogue": dialogue_report,
        "named_regressions": critical_report,
        "capacity": capacity_report,
        "failures": failures,
        "identity": {
            "run_id": manifest["run_id"],
            "baseline_build_id": manifest["baseline_build_id"],
            "candidate_build_id": manifest["candidate_build_id"],
            "model_ids": manifest["model_ids"],
        },
        "provenance_note": (
            "The evaluator checks submitted observations and collector attestations; it cannot "
            "authenticate that identities or measurements came from a disposable stage."
        ),
    }


def _read_bounded(path: Path) -> bytes:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise QualificationInputError("input must be a regular file")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise QualificationInputError("input must be a regular file")
            data = source.read(MAX_INPUT_BYTES + 1)
    except QualificationInputError:
        raise
    except OSError:
        raise QualificationInputError("input must be a readable regular file") from None
    if len(data) > MAX_INPUT_BYTES:
        raise QualificationInputError(f"input exceeds {MAX_INPUT_BYTES} bytes")
    return data


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate offline general chat stage observations."
    )
    parser.add_argument("--input", required=True, type=Path, help="bounded JSONL observations")
    parser.add_argument(
        "--group",
        action="append",
        required=True,
        help="one of exactly four lowercase group labels (repeat four times)",
    )
    args = parser.parse_args(argv)
    if len(args.group) != 4 or len(set(args.group)) != 4:
        parser.error("exactly four distinct --group values are required")
    if any(GROUP_RE.fullmatch(group) is None for group in args.group):
        parser.error("invalid group label")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    try:
        rows = parse_jsonl(_read_bounded(args.input))
        report = evaluate(rows, tuple(args.group))
    except QualificationInputError as exc:
        report = {
            "status": "FAIL",
            "qualifies": False,
            "failures": [str(exc)],
            "provenance_note": "No qualification is inferred from invalid or missing evidence.",
        }
    json.dump(report, sys.stdout, indent=2, sort_keys=True, allow_nan=False)
    sys.stdout.write("\n")
    return 0 if report["qualifies"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
