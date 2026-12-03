"""OpenTelemetry observability sink.

Install with ``pip install 'agskillmanager[otel]'``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from skill_manager._optional import optional_import
from skill_manager.observability import SkillObservabilityEvent, SkillObservabilitySink

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def _nanoseconds(moment: datetime) -> int:
    return (moment - _EPOCH) // _MICROSECOND * 1_000


class OpenTelemetrySinkConfig(BaseModel):
    """The single input of `OpenTelemetrySkillObservabilitySink`.

    Attributes:
        tracer: Tracer to create spans with.
        meter: Meter to create the event counter with.
        tracer_provider: SDK tracer provider, used when ``tracer`` is omitted.
        meter_provider: SDK meter provider, used when ``meter`` is omitted.
        instrumentation_name: Tracer and meter name.
        counter_name: Name of the event counter.
        owns_providers: Shut the given providers down in `aclose`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    tracer: Any = None
    meter: Any = None
    tracer_provider: Any = None
    meter_provider: Any = None
    instrumentation_name: str = Field(default="skill_manager", min_length=1)
    counter_name: str = Field(default="skill_manager.events", min_length=1)
    owns_providers: bool = False


class OpenTelemetrySkillObservabilitySink(SkillObservabilitySink):
    """Emit each Skill event as an OpenTelemetry span and count it as a metric.

    Each event becomes a zero-duration span named after the event, stamped with
    its time and attributes, and created with ``tracer.start_span`` so the
    current span context never changes; the span's parent is the span current
    at emit time. The event counter (``skill_manager.events`` by default) is
    incremented with an ``event.name`` attribute.

    Pass SDK providers to let the sink flush them on `aclose`; set
    ``owns_providers=True`` to shut them down instead. Without providers or an
    explicit tracer and meter, the global providers are used and never flushed
    or shut down by the sink.

    Args:
        config: Tracing and metrics setup; defaults to the global providers.
    """

    def __init__(self, config: OpenTelemetrySinkConfig | None = None) -> None:
        config = config if config is not None else OpenTelemetrySinkConfig()
        instrumentation_name = config.instrumentation_name
        tracer, meter = config.tracer, config.meter
        tracer_provider, meter_provider = config.tracer_provider, config.meter_provider
        if tracer is None:
            tracer = (
                tracer_provider.get_tracer(instrumentation_name)
                if tracer_provider is not None
                else optional_import("opentelemetry.trace", "otel").get_tracer(instrumentation_name)
            )
        if meter is None:
            meter = (
                meter_provider.get_meter(instrumentation_name)
                if meter_provider is not None
                else optional_import("opentelemetry.metrics", "otel").get_meter(
                    instrumentation_name
                )
            )
        self.tracer = tracer
        self.tracer_provider = tracer_provider
        self.meter_provider = meter_provider
        self.owns_providers = config.owns_providers
        self._counter = meter.create_counter(
            config.counter_name, unit="{event}", description="Skill lifecycle events"
        )

    async def emit(self, event: SkillObservabilityEvent) -> None:
        """Record ``event`` as a span and a counter increment."""
        timestamp = _nanoseconds(event.occurred_at)
        span = self.tracer.start_span(
            event.name, attributes=dict(event.attributes), start_time=timestamp
        )
        span.end(end_time=timestamp)
        self._counter.add(1, {"event.name": event.name})

    async def aclose(self) -> None:
        """Flush, or shut down when owned, the configured providers."""
        for provider in (self.tracer_provider, self.meter_provider):
            if provider is not None:
                await asyncio.to_thread(_close, provider, shutdown=self.owns_providers)


def _close(provider: Any, *, shutdown: bool) -> None:
    if shutdown:
        provider.shutdown()
    else:
        provider.force_flush()


__all__ = ["OpenTelemetrySinkConfig", "OpenTelemetrySkillObservabilitySink"]
