"""Decode the official OTLP protobuf envelope into the receiver's JSON mapping."""

from google.protobuf.json_format import MessageToDict
from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from .otlp import ATTRIBUTES, MAX_SPANS


def _attributes(attributes):
    return [
        MessageToDict(a, use_integers_for_enums=True)
        for a in attributes
        if a.key in ATTRIBUTES
    ]


def decode(payload):
    request = ExportTraceServiceRequest()
    try:
        request.ParseFromString(payload)
    except DecodeError as exc:
        raise ValueError("Invalid protobuf") from exc
    resources = []
    count = 0
    for resource in request.resource_spans:
        scopes = []
        for scope in resource.scope_spans:
            count += len(scope.spans)
            if count > MAX_SPANS:
                raise ValueError("Maximum 256 spans per request")
            spans = []
            for raw in scope.spans:
                spans.append(
                    {
                        "traceId": raw.trace_id.hex(),
                        "spanId": raw.span_id.hex(),
                        "parentSpanId": raw.parent_span_id.hex(),
                        "name": raw.name,
                        "startTimeUnixNano": raw.start_time_unix_nano,
                        "endTimeUnixNano": raw.end_time_unix_nano,
                        "status": {"code": raw.status.code},
                        "attributes": _attributes(raw.attributes),
                    }
                )
            scopes.append({"spans": spans})
        resources.append(
            {
                "resource": {"attributes": _attributes(resource.resource.attributes)},
                "scopeSpans": scopes,
            }
        )
    return {"resourceSpans": resources}
