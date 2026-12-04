from __future__ import annotations

import asyncio
import traceback
from datetime import datetime

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, Sum
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import ValidationError

from skill_manager import SkillObservabilityEvent
from skill_manager.otel import OpenTelemetrySinkConfig, OpenTelemetrySkillObservabilitySink


@pytest.mark.parametrize("owned", [True, False])
async def test_spans_metrics_and_provider_ownership(owned: bool) -> None:
    exporter = InMemorySpanExporter()
    traces = TracerProvider()
    traces.add_span_processor(SimpleSpanProcessor(exporter))
    reader = InMemoryMetricReader()
    metrics = MeterProvider(metric_readers=[reader])
    sink = OpenTelemetrySkillObservabilitySink(
        OpenTelemetrySinkConfig(
            tracer_provider=traces,
            meter_provider=metrics,
            owns_providers=owned,
            instrumentation_name="agents",
            counter_name="agents.skill_events",
        )
    )
    event = SkillObservabilityEvent(name="skill.test", attributes={"count": 2})
    await sink.emit(event)
    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == event.name
    assert spans[0].start_time == spans[0].end_time
    assert spans[0].instrumentation_scope is not None
    assert spans[0].instrumentation_scope.name == "agents"
    data = reader.get_metrics_data()
    assert data is not None
    metric = data.resource_metrics[0].scope_metrics[0].metrics[0]
    assert metric.name == "agents.skill_events"
    assert isinstance(metric.data, Sum)
    assert metric.data.data_points[0].value == 1
    await sink.aclose()
    if not owned:
        traces.shutdown()
        metrics.shutdown()


async def test_global_and_explicit_instrumentation() -> None:
    sink = OpenTelemetrySkillObservabilitySink()
    await sink.emit(SkillObservabilityEvent(name="skill.global"))
    await sink.aclose()
    traces = TracerProvider()
    metrics = MeterProvider()
    tracer = traces.get_tracer("test")
    sink = OpenTelemetrySkillObservabilitySink(
        OpenTelemetrySinkConfig(tracer=tracer, meter=metrics.get_meter("test"))
    )
    assert sink.tracer is tracer
    await sink.aclose()
    traces.shutdown()
    metrics.shutdown()


class Provider:
    def __init__(self, name: str, *, fail: bool = False) -> None:
        self.name = name
        self.fail = fail
        self.calls: list[str] = []

    def _call(self, operation: str) -> None:
        self.calls.append(operation)
        if self.fail:
            raise RuntimeError(self.name)

    def get_tracer(self, name: str) -> object:
        return TracerProvider().get_tracer(name)

    def get_meter(self, name: str) -> object:
        return MeterProvider().get_meter(name)

    def force_flush(self) -> None:
        self._call("flush")

    def shutdown(self) -> None:
        self._call("shutdown")


WITHHELD = "RuntimeError raised by an injected component or library; its message is withheld"


@pytest.mark.parametrize(("owned", "operation"), [(False, "flush"), (True, "shutdown")])
async def test_a_failed_provider_is_retried_alone(owned: bool, operation: str) -> None:
    traces, metrics = Provider("traces-secret", fail=True), Provider("metrics")
    sink = OpenTelemetrySkillObservabilitySink(
        OpenTelemetrySinkConfig(
            tracer_provider=traces, meter_provider=metrics, owns_providers=owned
        )
    )
    with pytest.raises(ExceptionGroup) as caught:
        await sink.aclose()
    assert [str(error) for error in caught.value.exceptions] == [WITHHELD]
    assert "traces-secret" not in "".join(traceback.format_exception(caught.value))
    assert traces.calls == metrics.calls == [operation]
    # Events are dropped from the moment closing starts, even if it failed.
    await sink.emit(SkillObservabilityEvent(name="skill.dropped"))
    traces.fail = False
    await sink.aclose()
    assert (traces.calls, metrics.calls) == ([operation] * 2, [operation])
    await sink.aclose()
    assert (traces.calls, metrics.calls) == ([operation] * 2, [operation])


async def test_one_provider_for_traces_and_metrics_is_closed_once() -> None:
    provider = Provider("both")
    sink = OpenTelemetrySkillObservabilitySink(
        OpenTelemetrySinkConfig(
            tracer_provider=provider, meter_provider=provider, owns_providers=True
        )
    )
    await asyncio.gather(sink.aclose(), sink.aclose())
    assert provider.calls == ["shutdown"]


async def test_a_flush_that_times_out_is_a_retryable_failure() -> None:
    class Slow(Provider):
        def force_flush(self) -> bool:  # pyrefly: ignore[bad-override]
            self.calls.append("flush")
            return len(self.calls) > 1

    provider = Slow("slow")
    sink = OpenTelemetrySkillObservabilitySink(OpenTelemetrySinkConfig(tracer_provider=provider))
    with pytest.raises(ExceptionGroup) as caught:
        await sink.aclose()
    assert [str(error) for error in caught.value.exceptions] == [
        "an OpenTelemetry provider did not flush in time"
    ]
    await sink.aclose()
    assert provider.calls == ["flush", "flush"]


def test_events_need_aware_timestamps_and_freeze_attributes() -> None:
    with pytest.raises(ValidationError):
        SkillObservabilityEvent(name="skill.test", occurred_at=datetime(2026, 1, 1))  # noqa: DTZ001
    for attributes in ({"value": float("nan")}, {"api_key": "x"}, {"nested": [1]}):
        with pytest.raises(ValidationError):
            SkillObservabilityEvent(name="skill.test", attributes=attributes)  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValidationError):
        SkillObservabilityEvent(name="Skill")
    event = SkillObservabilityEvent(name="skill.test", attributes={"count": 1})
    with pytest.raises(TypeError):
        event.attributes["count"] = 2  # pyrefly: ignore[unsupported-operation]
