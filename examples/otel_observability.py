"""Export Skill traces and metrics through an injected OTel SDK."""

import asyncio
import os

from _shared import sample_skill, show
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from skill_manager import (
    BuildBundleRequest,
    DiscoverSkillsRequest,
    RegisterSkillRequest,
    SkillManager,
    SkillManagerSetup,
)
from skill_manager.otel import OpenTelemetrySinkConfig, OpenTelemetrySkillObservabilitySink


async def main() -> None:
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318").rstrip("/")
    resource = Resource.create({"service.name": "agskillmanager-example"})
    traces = TracerProvider(resource=resource)
    traces.add_span_processor(
        SimpleSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces"))
    )
    metrics = MeterProvider(
        resource=resource,
        metric_readers=[
            PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=f"{endpoint}/v1/metrics"))
        ],
    )
    sink = OpenTelemetrySkillObservabilitySink(
        OpenTelemetrySinkConfig(tracer_provider=traces, meter_provider=metrics, owns_providers=True)
    )
    try:
        async with SkillManager(SkillManagerSetup(observability_sink=sink)) as manager:
            await manager.register_skill(RegisterSkillRequest(skill=sample_skill()))
            await manager.discover(DiscoverSkillsRequest(query="ticket"))
            await manager.build_bundle(BuildBundleRequest(skills=("summarize-ticket",)))
    finally:
        await sink.aclose()
    show("OTel export complete", {"endpoint": endpoint, "service": "agskillmanager-example"})


if __name__ == "__main__":
    asyncio.run(main())
