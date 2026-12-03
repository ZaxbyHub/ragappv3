"""Behavioral tests for the local OTLP counter bridge."""

import sys
from types import ModuleType

import pytest

from app.config import settings
from app.services import telemetry


@pytest.fixture
def otlp_counters(monkeypatch):
    """Install fake OTel modules and restore both modules and bridge globals."""
    counters = {"providers": []}

    class Counter:
        def __init__(self):
            self.values = []

        def add(self, amount, attributes=None):
            self.values.append((amount, attributes))

    class Meter:
        def create_counter(self, name):
            counters[name] = Counter()
            return counters[name]

    class MeterProvider:
        def __init__(self, metric_readers, resource):
            self.metric_readers = metric_readers
            self.resource = resource
            counters["providers"].append(self)

        def get_meter(self, name):
            return Meter()

    class MetricReader:
        def __init__(self, exporter):
            self.exporter = exporter

    class MetricExporter:
        def __init__(self, endpoint):
            self.endpoint = endpoint

    class Resource:
        @staticmethod
        def create(attributes):
            return attributes

    names = (
        "opentelemetry",
        "opentelemetry.metrics",
        "opentelemetry.exporter",
        "opentelemetry.exporter.otlp",
        "opentelemetry.exporter.otlp.proto",
        "opentelemetry.exporter.otlp.proto.http",
        "opentelemetry.exporter.otlp.proto.http.metric_exporter",
        "opentelemetry.sdk",
        "opentelemetry.sdk.metrics",
        "opentelemetry.sdk.metrics.export",
        "opentelemetry.sdk.resources",
    )
    modules = {name: ModuleType(name) for name in names}
    modules["opentelemetry"].metrics = modules["opentelemetry.metrics"]
    modules["opentelemetry.metrics"].set_meter_provider = lambda provider: None
    modules["opentelemetry.exporter.otlp.proto.http.metric_exporter"].OTLPMetricExporter = (
        MetricExporter
    )
    modules["opentelemetry.sdk.metrics"].MeterProvider = MeterProvider
    modules["opentelemetry.sdk.resources"].Resource = Resource
    modules["opentelemetry.sdk.metrics.export"].PeriodicExportingMetricReader = (
        MetricReader
    )
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.setattr(telemetry, "_singleton", None)
    monkeypatch.setattr(telemetry, "_otel_export_started", False)
    monkeypatch.setattr(telemetry, "_otel_attach", None, raising=False)
    monkeypatch.setattr(settings, "telemetry_enabled", True)
    monkeypatch.setattr(settings, "telemetry_registry_dir", "")
    return counters


def test_otlp_exports_only_local_contribution(tmp_path, monkeypatch, otlp_counters):
    peer = telemetry.Telemetry(registry_dir=tmp_path)
    for index in range(3):
        peer.record_chat_turn(f"peer-{index}")

    local = telemetry.Telemetry(registry_dir=tmp_path)
    monkeypatch.setattr(telemetry, "_singleton", local)
    assert telemetry.maybe_init_otel_export()
    local.record_chat_turn("local")

    assert local._aggregate_counts()["chat_turns"] == 4
    assert otlp_counters["ragapp_chat_turns_total"].values == [(1, None)]


def test_otlp_rebind_exports_new_instance_and_ignores_old(
    tmp_path, monkeypatch, otlp_counters
):
    old = telemetry.Telemetry(registry_dir=tmp_path)
    monkeypatch.setattr(telemetry, "_singleton", old)
    assert telemetry.maybe_init_otel_export()
    old.record_chat_turn("old")
    provider = otlp_counters["providers"][0]
    instance_id = provider.resource["service.instance.id"]

    new = telemetry.init_telemetry(registry_dir=tmp_path)
    new.record_chat_turn("new")
    old.record_chat_turn("stale")

    assert otlp_counters["ragapp_chat_turns_total"].values == [
        (1, None),
        (1, None),
    ]
    assert otlp_counters["providers"] == [provider]
    assert provider.resource["service.instance.id"] == instance_id
    assert instance_id


def test_independent_otlp_initializations_have_distinct_instance_ids(
    monkeypatch, otlp_counters
):
    monkeypatch.setattr(telemetry, "_singleton", telemetry.Telemetry())
    assert telemetry.maybe_init_otel_export()
    first = otlp_counters["providers"][0].resource["service.instance.id"]

    # Simulate a separate worker's fresh bridge state without a real exporter.
    monkeypatch.setattr(telemetry, "_singleton", telemetry.Telemetry())
    monkeypatch.setattr(telemetry, "_otel_export_started", False)
    monkeypatch.setattr(telemetry, "_otel_attach", None)
    assert telemetry.maybe_init_otel_export()
    second = otlp_counters["providers"][1].resource["service.instance.id"]

    assert first and second and first != second
