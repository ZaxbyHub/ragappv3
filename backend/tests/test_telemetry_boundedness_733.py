"""Issue #733 regression checks for bounded per-turn telemetry retention."""

import pytest

from app.services import telemetry as telemetry_module
from app.services.telemetry import Telemetry


def test_stage_and_first_useful_details_are_documented_as_local_measurements():
    recorder = Telemetry(enabled=True)
    turn_id = "local-only-measurement-id"
    recorder.record_stage(turn_id, "generation", 0.25)
    recorder.record_first_useful_content(turn_id, 0.1)

    snapshot = recorder.snapshot()
    assert snapshot["stage_durations"][turn_id]["generation"] == 0.25
    assert snapshot["first_useful_content"][turn_id] == 0.1
    assert turn_id not in recorder.metrics_text()
    documentation = " ".join((telemetry_module.__doc__ or "").split())
    assert "stage durations, and first-useful-content latency are retained for local snapshots" in documentation


def test_per_turn_measurement_retention_is_bounded_and_keeps_recent_turn():
    telemetry = Telemetry(enabled=True)

    for turn_number in range(25_000):
        turn_id = f"turn-{turn_number}"
        telemetry.record_stage(turn_id, "generation", turn_number / 1000)
        telemetry.record_stage(turn_id, "retrieval", turn_number / 2000)
        telemetry.record_first_useful_content(turn_id, turn_number / 100)
        telemetry.record_queue_wait("chat", turn_number / 1000, depth=turn_number)

    at_25k = telemetry.snapshot()
    stage_count_at_25k = len(at_25k["stage_durations"])
    first_useful_count_at_25k = len(at_25k["first_useful_content"])
    queue_wait_count_at_25k = len(at_25k["queue_waits"]["chat"])
    queue_depth_count_at_25k = len(at_25k["queue_depths"]["chat"])

    for turn_number in range(25_000, 50_000):
        turn_id = f"turn-{turn_number}"
        telemetry.record_stage(turn_id, "generation", turn_number / 1000)
        telemetry.record_stage(turn_id, "retrieval", turn_number / 2000)
        telemetry.record_first_useful_content(turn_id, turn_number / 100)
        telemetry.record_queue_wait("chat", turn_number / 1000, depth=turn_number)

    after_50k = telemetry.snapshot()

    assert len(after_50k["stage_durations"]) <= stage_count_at_25k, (
        "stage-duration state grew after another 25,000 turns"
    )
    assert len(after_50k["first_useful_content"]) <= first_useful_count_at_25k, (
        "first-useful-content state grew after another 25,000 turns"
    )
    assert len(after_50k["queue_waits"]["chat"]) <= queue_wait_count_at_25k, (
        "queue-wait history grew after another 25,000 turns"
    )
    assert len(after_50k["queue_depths"]["chat"]) <= queue_depth_count_at_25k, (
        "queue-depth history grew after another 25,000 turns"
    )
    assert after_50k["stage_durations"]["turn-49999"]["generation"] == pytest.approx(
        49.999
    )
    assert after_50k["stage_durations"]["turn-49999"]["retrieval"] == pytest.approx(
        24.9995
    )
    assert after_50k["first_useful_content"]["turn-49999"] == pytest.approx(
        499.99
    )
