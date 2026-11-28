"""Official exporter over OTLP/HTTP protobuf. Requires the exporter in requirements-dev.txt."""

import os

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

provider = TracerProvider(resource=Resource.create({"service.name": "catalog-agent"}))
provider.add_span_processor(
    SimpleSpanProcessor(
        OTLPSpanExporter(
            endpoint=os.getenv("SECONDPASS_URL", "http://127.0.0.1:8040")
            + "/v1/traces",
            headers={"Authorization": "Bearer " + os.environ["SECONDPASS_INGEST_KEY"]},
        )
    )
)
tracer = provider.get_tracer("catalog-example")
with tracer.start_as_current_span("catalog.turn"):
    with tracer.start_as_current_span("inventory.lookup") as span:
        span.set_attribute("openinference.span.kind", "TOOL")
        span.set_attribute("output.value", "In stock")
provider.shutdown()
