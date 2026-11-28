import json
from concurrent.futures import ThreadPoolExecutor

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from secondpass.db import connection
from secondpass.sdk import BufferedClient, Client


def record(id="sdk"):
    return {
        "id": id,
        "session": "example",
        "agent": "custom",
        "spans": [
            {
                "id": "s",
                "name": "tool",
                "kind": "tool",
                "input": {
                    "password": "sensitive",
                    "note": "person@example.com",
                    "header": "Bearer my-secret-value",
                },
            }
        ],
    }


def test_sdk_isolation_search_atomic_duplicates(service):
    c = service.client
    sdk = Client(service.url, service.keys["ingest"])
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: sdk.send(record()), range(2)))
    assert sum(r["accepted"] for r in results) == 1
    assert c.get("/api/traces?q=custom").json()["total"] == 1
    response = c.get("/api/traces/sdk")
    assert response.status_code == 200
    assert all(
        x not in response.text
        for x in (
            "sensitive",
            "person@example.com",
            "my-secret-value",
            service.keys["review"],
        )
    )
    assert response.json()["spans"][0]["input"]["password"] == "[redacted]"
    conflict = c.post(
        "/api/traces",
        json={"traces": [record("rolled-back"), record() | {"agent": "changed"}]},
    )
    assert conflict.status_code == 409
    assert c.get("/api/traces/rolled-back").status_code == 404
    assert c.get("/api/project", headers={"authorization": "unused"}).status_code == 401
    assert (
        c.get(
            "/api/project",
            headers={"authorization": "Bearer " + service.keys["ingest"]},
        ).status_code
        == 403
    )
    assert (
        c.get(
            "/api/traces/sdk",
            headers={"authorization": "Bearer " + service.other["review"]},
        ).status_code
        == 404
    )
    assert c.get("/api/project").json()["id"] == service.keys["project"]
    with BufferedClient(sdk) as b:
        assert b.submit(record("buffered"))
    assert b.sent == 1 and not b.submit(record())


def test_validation_redaction_size_and_retention(service):
    c = service.client
    invalid = c.post(
        "/api/traces", json={"traces": [record() | {"duration_ms": "secret-value"}]}
    )
    assert invalid.status_code == 422 and "secret-value" not in invalid.text
    assert c.post("/api/traces", content=b" " * 525000).status_code == 413
    assert c.post("/api/traces", json={"traces": [record()]}).status_code == 200
    with connection(service.path, write=True) as db:
        db.execute("UPDATE traces SET recorded=0 WHERE id='sdk'")
    assert (
        c.put(
            "/api/project",
            json={"name": "Example", "retention_days": 2, "redact_pii": True},
        ).status_code
        == 200
    )
    assert c.get("/api/traces/sdk").status_code == 404


def test_official_otlp_exporter_sends_separate_batches(service):
    provider = TracerProvider(resource=Resource.create({"service.name": "otel-sample"}))
    provider.add_span_processor(
        SimpleSpanProcessor(
            OTLPSpanExporter(
                endpoint=service.url + "/v1/traces",
                headers={"Authorization": "Bearer " + service.keys["ingest"]},
                timeout=3,
            )
        )
    )
    tracer = provider.get_tracer("integration")
    try:
        with tracer.start_as_current_span("turn") as parent:
            tid = format(parent.get_span_context().trace_id, "032x")
            with tracer.start_as_current_span("completion") as llm:
                llm.set_attribute("openinference.span.kind", "LLM")
                llm.set_attribute("gen_ai.usage.input_tokens", 12)
                llm.set_attribute("gen_ai.request.model", "sample-model")
        t = service.client.get("/api/traces/" + tid).json()
        assert t["agent"] == "otel-sample" and t["model"] == "sample-model"
        assert t["input_tokens"] == 12
        assert next(s for s in t["spans"] if s["kind"] == "llm")["parent"] == format(
            parent.get_span_context().span_id, "016x"
        )
    finally:
        provider.shutdown()


def test_otlp_json_malformed_and_deduplication(service):
    c = service.client
    tid = "1" * 32
    span = {
        "traceId": tid,
        "spanId": "a" * 16,
        "name": "call",
        "startTimeUnixNano": "100",
        "endTimeUnixNano": "500",
        "status": {"code": 1},
    }
    payload = {"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}
    for _ in range(2):
        assert c.post("/v1/traces", json=payload).json() == {}
    assert len(c.get("/api/traces/" + tid).json()["spans"]) == 1
    span["name"] = "conflict"
    assert c.post("/v1/traces", json=payload).status_code == 409
    assert c.post("/v1/traces", json={"resourceSpans": [1]}).status_code == 400
    assert (
        c.post(
            "/v1/traces",
            content=b"bad",
            headers={"Content-Type": "application/x-protobuf"},
        ).status_code
        == 400
    )


def test_training_http_consent_delete_and_isolation(service):
    c = service.client
    path = "/api/traces/case-106-run1"
    assert (
        c.post(
            path + "/training", json={"license": "allowed", "authorized": False}
        ).status_code
        == 422
    )
    assert (
        c.post(
            path + "/training", json={"license": "Apache-2.0", "authorized": True}
        ).status_code
        == 200
    )
    assert (
        json.loads(c.get("/api/training/export").text)["messages"][-1]["content"]
        == "Your refund was issued."
    )
    assert (
        c.get(
            "/api/training/export",
            headers={"Authorization": "Bearer " + service.other["review"]},
        ).text
        == ""
    )
    assert c.delete(path).status_code == 200
    assert c.get("/api/training/export").text == ""
