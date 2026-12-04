"""Counter continuity checks for the multiprocess registry (issue #732)."""

import json
import os
from pathlib import Path

import pytest

from app.services import telemetry


def _chat_turns(recorder: telemetry.Telemetry) -> int:
    samples = recorder.metrics_text().splitlines()
    sample = next(line for line in samples if line.startswith("ragapp_chat_turns_total "))
    return int(sample.split()[-1])


def test_idle_live_workers_keep_contributing(tmp_path, monkeypatch):
    monkeypatch.setattr(telemetry, "_PROCESS_DOMAIN", "0123456789abcdef", raising=False)
    worker = telemetry.Telemetry(registry_dir=tmp_path)
    scraper = telemetry.Telemetry(registry_dir=tmp_path)
    worker.record_chat_turn("idle-peer-turn")
    shard, = tmp_path.glob("telemetry-*.json")
    stale = shard.stat().st_mtime - 2 * telemetry._SHARD_STALE_SECONDS
    os.utime(shard, (stale, stale))

    assert _chat_turns(scraper) == 1
    assert shard.exists()


def test_queue_history_fits_in_a_small_shard(tmp_path):
    telemetry_worker = telemetry.Telemetry(registry_dir=tmp_path)
    for _ in range(1_000):
        telemetry_worker.record_queue_wait("chat", 0.123456789, depth=10_000)
    telemetry_worker.record_chat_turn("completed-turn")
    shard, = tmp_path.glob("telemetry-*.json")

    assert shard.stat().st_size < 4_096


def test_weighted_queue_average_combines_compact_and_legacy_shards(tmp_path):
    compact = telemetry.Telemetry(registry_dir=tmp_path)
    for _ in range(3):
        compact.record_queue_wait("chat", 10.0, depth=9)
    compact.record_chat_turn("persist-compact-window")

    legacy = tmp_path / "telemetry-legacy-peer.json"
    legacy.write_text(
        json.dumps({"queue_waits": {"chat": [0.0]}, "queue_depths": {"chat": [7]}}),
        encoding="utf-8",
    )
    scraper = telemetry.Telemetry(registry_dir=tmp_path)
    samples = scraper.metrics_text().splitlines()
    queue_wait = next(
        line for line in samples
        if line.startswith('ragapp_queue_wait_seconds{admission_class="chat"} ')
    )
    assert float(queue_wait.rsplit(" ", 1)[1]) == pytest.approx(7.5)


def test_retired_compact_queue_samples_do_not_contribute_to_gauges(tmp_path):
    retired = tmp_path / "retired-telemetry-old-worker.json"
    retired.write_text(
        json.dumps({
            "chat_turns": 3,
            "queue_summaries": {"chat": {"count": 1, "sum": 99.0, "depth": 90}},
        }),
        encoding="utf-8",
    )
    reader = telemetry.Telemetry(registry_dir=tmp_path)
    reader.record_queue_wait("chat", 1.0, depth=2)

    output = reader.metrics_text()
    assert _chat_turns(reader) == 3
    assert 'ragapp_queue_wait_seconds{admission_class="chat"} 1.000000' in output
    assert 'ragapp_queue_depth{admission_class="chat"} 2' in output


@pytest.mark.parametrize(
    "summary",
    [
        {"count": -1, "sum": 0, "depth": 1},
        {"count": 201, "sum": 1, "depth": 1},
        {"count": 1, "sum": float("inf"), "depth": 1},
        {"count": 1, "sum": 0, "depth": True},
        {"count": 1, "sum": 0, "depth": 1.5},
    ],
)
def test_malformed_compact_queue_summary_is_rejected(summary):
    valid, _ = telemetry._valid_shard({"queue_summaries": {"chat": summary}})
    assert not valid


def test_shard_cannot_double_count_legacy_and_compact_queue_data():
    valid, _ = telemetry._valid_shard({
        "queue_waits": {"chat": [1.0]},
        "queue_depths": {"chat": [2]},
        "queue_summaries": {"chat": {"count": 1, "sum": 1.0, "depth": 2}},
    })
    assert not valid


def test_retiring_a_dead_worker_preserves_its_counter(tmp_path, monkeypatch):
    monkeypatch.setattr(telemetry, "_PROCESS_DOMAIN", "0123456789abcdef", raising=False)
    worker = telemetry.Telemetry(registry_dir=tmp_path)
    scraper = telemetry.Telemetry(registry_dir=tmp_path)
    worker.record_chat_turn("peer-turn")
    shard, = tmp_path.glob("telemetry-*.json")
    before_retirement = _chat_turns(scraper)

    now = shard.stat().st_mtime
    stale = now - telemetry._SHARD_STALE_SECONDS - 1
    os.utime(shard, (stale, stale))
    monkeypatch.setattr(telemetry, "_pid_alive", lambda _pid: False)

    assert _chat_turns(scraper) == before_retirement == 1
    assert not shard.exists()
    assert (tmp_path / f"retired-{shard.name}").exists()
    replacement = telemetry.Telemetry(registry_dir=tmp_path)
    assert _chat_turns(replacement) == before_retirement


def test_scrape_counts_a_shard_moved_between_enumeration_and_read(
    tmp_path, monkeypatch
):
    worker = telemetry.Telemetry(registry_dir=tmp_path)
    scraper = telemetry.Telemetry(registry_dir=tmp_path)
    worker.record_chat_turn("turn-before-race")
    shard, = tmp_path.glob("telemetry-*.json")
    retired = tmp_path / f"retired-{shard.name}"
    read_text = Path.read_text

    def move_after_enumeration(path, *args, **kwargs):
        if path == shard and path.exists():
            os.replace(path, retired)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", move_after_enumeration)

    assert _chat_turns(scraper) == 1
    assert retired.exists()
    assert _chat_turns(scraper) == 1


def test_failed_write_replaces_stale_local_snapshot_without_dropping_peer(
    tmp_path, monkeypatch
):
    worker = telemetry.Telemetry(registry_dir=tmp_path)
    peer = telemetry.Telemetry(registry_dir=tmp_path)
    worker.record_chat_turn("persisted-turn")
    peer.record_chat_turn("peer-turn")
    write_text = Path.write_text

    def fail_worker_write(path, *args, **kwargs):
        if path.name == f"{worker._shard_name}.tmp":
            raise OSError("registry unavailable")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_worker_write)
    worker.record_chat_turn("unpersisted-turn")

    assert _chat_turns(worker) == 3


def test_failed_first_write_reports_local_turns_without_a_shard(
    tmp_path, monkeypatch
):
    worker = telemetry.Telemetry(registry_dir=tmp_path)
    write_text = Path.write_text

    def fail_worker_write(path, *args, **kwargs):
        if path.name == f"{worker._shard_name}.tmp":
            raise OSError("registry unavailable")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_worker_write)
    worker.record_chat_turn("first-unpersisted-turn")
    worker.record_chat_turn("second-unpersisted-turn")

    assert not list(tmp_path.glob("telemetry-*.json"))
    assert _chat_turns(worker) == 2
