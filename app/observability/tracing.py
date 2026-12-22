"""OpenTelemetry distributed tracing setup for Nimbus Connect Guardian.

Creates one root trace per customer message with child spans for coordinator,
specialists, tool calls, ``service_state_gate``, ``self_eval``, and async
background ``extractor``. Exports to Google Cloud Trace when
``ENABLE_CLOUD_TRACE=true`` and uses an in-memory or no-op exporter offline.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.config import get_config

logger = logging.getLogger(__name__)

SERVICE_NAME = "nimbus-guardian"


def configure_tracing(
    *,
    enable_cloud_trace: bool | None = None,
    in_memory: bool = False,
) -> tuple[trace.Tracer, InMemorySpanExporter | None]:
    """Configure an OpenTelemetry ``TracerProvider`` and return ``(tracer, in_memory_exporter)``."""
    cfg = get_config()
    use_cloud = (
        cfg.enable_cloud_trace if enable_cloud_trace is None else enable_cloud_trace
    )

    resource = Resource.create({"service.name": SERVICE_NAME})
    provider = TracerProvider(resource=resource)
    memory_exporter: InMemorySpanExporter | None = None

    if in_memory:
        memory_exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(memory_exporter))
    elif use_cloud:
        try:
            from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

            exporter: SpanExporter = CloudTraceSpanExporter(
                project_id=cfg.google_cloud_project or None
            )
            provider.add_span_processor(BatchSpanProcessor(exporter))
        except Exception:
            logger.warning(
                "Cloud Trace exporter unavailable; falling back to local no-op tracing.",
                exc_info=True,
            )

    tracer = provider.get_tracer(SERVICE_NAME)
    return tracer, memory_exporter


@contextmanager
def trace_span(
    tracer: trace.Tracer,
    name: str,
    attributes: dict[str, Any] | None = None,
) -> Iterator[trace.Span]:
    """Start a traced span with safe primitive attributes."""
    with tracer.start_as_current_span(name) as span:
        if attributes:
            for k, v in attributes.items():
                if v is not None:
                    span.set_attribute(
                        k, str(v) if not isinstance(v, (bool, int, float, str)) else v
                    )
        yield span
