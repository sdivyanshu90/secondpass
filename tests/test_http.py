import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from secondpass.api import credential_for_digest, credential_transaction
from secondpass.db import connection, digest, issue_key, issue_reviewer, revoke_reviewer
from secondpass.sdk import BufferedClient, Client


@pytest.mark.parametrize("scope", ["ingest", "review"])
def test_rotation_invalidates_authenticated_identity_before_write(workspace, scope):
    project = workspace.keys["project"]
    with connection(workspace.path) as db:
        earlier = credential_for_digest(db, digest(workspace.keys[scope]))
    with connection(workspace.path, write=True) as db:
        db.execute("DELETE FROM credentials WHERE project=? AND scope=?", (project, scope))
        replacement = credential_for_digest(db, digest(issue_key(db, project, scope)))
    with pytest.raises(HTTPException) as error:
        with credential_transaction(workspace.path, earlier):
            pytest.fail("An expired identity reached the write transaction")
    assert error.value.status_code == 401
    with credential_transaction(workspace.path, replacement) as (_, active_project, _):
        assert active_project == project


def test_individual_reviewer_roles_attribution_and_revocation(service):
    project = service.keys["project"]
    cli = [sys.executable, "-m", "secondpass", "--db", str(service.path)]
    sam = json.loads(subprocess.check_output(cli + ["issue-reviewer", project, "Sam"]))
    alex = json.loads(subprocess.check_output(cli + ["issue-reviewer", project, "Alex"]))
    c = service.client
    sam_key = {"Authorization": "Bearer " + sam["review"]}
    alex_key = {"Authorization": "Bearer " + alex["review"]}

    access = c.get("/api/project", headers=sam_key).raise_for_status().json()["access"]
    assert access == {"role": "reviewer", "reviewer": "Sam"}
    other = service.other["project"]
    assert c.get("/api/project", headers=sam_key).json()["id"] != other
    assert c.delete("/api/traces/case-101-run1", headers=sam_key).status_code == 403
    assert c.post("/api/traces", headers=sam_key, json={"traces": [record()]}).status_code == 403

    trace = "/api/traces/case-101-run1"
    c.post(trace + "/annotations", headers=sam_key, json={
        "category": "domain_failure", "evidence": "The receipt shows a declined refund.",
        "reviewer": "Spoofed name",
    }).raise_for_status()
    findings = c.get(trace).raise_for_status().json()["findings"]
    assert {f["evaluator"] for f in findings if f["method"] == "human-annotation"} == {"reviewer/Sam"}
    c.post(trace + "/training", headers=sam_key, json={
        "authorized": True, "license": "Apache-2.0",
        "correction": "The refund could not be issued.",
    }).raise_for_status()

    issue = next(
        row["id"] for row in c.get("/api/issues").raise_for_status().json()
        if row["category"] == "failed_refund_claim"
    )
    c.post("/api/issues/" + issue, headers=sam_key, json={"status": "reviewed"}).raise_for_status()
    experiment = c.post("/api/experiments", headers=sam_key, json={
        "cluster": issue, "dataset": service.dataset,
    }).raise_for_status().json()["id"]
    decision = "/api/experiments/" + experiment
    assert c.post(decision, headers=sam_key, json={"action": "final"}).json()["status"] == "pending"
    subprocess.run(cli + ["revoke-reviewer", project, sam["id"]], check=True, capture_output=True)
    assert c.post(decision, headers=sam_key, json={"action": "approve"}).status_code == 401
    assert c.post(decision, headers=alex_key, json={"action": "approve"}).json()["status"] == "approved"
    activity = c.get("/api/overview").raise_for_status().json()["activity"]
    actors = {event["action"]: (event["actor"], event["reviewer"]) for event in activity}
    assert actors["trace.annotated"] == (sam["id"], "Sam")
    assert actors["training.consent"] == (sam["id"], "Sam")
    assert actors["experiment.pending"] == (sam["id"], "Sam")
    assert actors["experiment.approved"] == (alex["id"], "Alex")


def test_annotations_keep_distinct_authors_with_the_same_name(service):
    project = service.keys["project"]
    with connection(service.path, write=True) as db:
        first = issue_reviewer(db, project, "Lee")
        second = issue_reviewer(db, project, "Lee")
    trace = "/api/traces/case-101-run1"
    for token, evidence in (
        (service.keys["review"], "Owner-supplied author label"),
        (first["review"], "First observation"),
        (second["review"], "Second observation"),
    ):
        service.client.post(
            trace + "/annotations",
            headers={"Authorization": "Bearer " + token},
            json={"category": "domain_failure", "reviewer": "Lee", "evidence": evidence},
        ).raise_for_status()
    with connection(service.path, write=True) as db:
        revoke_reviewer(db, project, first["id"])
    detail = service.client.get(trace).raise_for_status().json()
    assert {a["reviewer"] for a in detail["annotations"]} == {"Lee"}
    assert {a["evidence"]: a["actor"] for a in detail["annotations"]} == {
        "Owner-supplied author label": None,
        "First observation": first["id"],
        "Second observation": second["id"],
    }
    finding = next(f for f in detail["findings"] if f["method"] == "human-annotation")
    assert finding["actor"] == second["id"]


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


def test_detector_setting_changes_future_findings_and_preserves_past_findings(service):
    c = service.client
    original = record("old-feedback") | {"feedback": "negative"}
    c.post("/api/traces", json={"traces": [original]}).raise_for_status()
    original_findings = c.get("/api/traces/old-feedback").json()["findings"]
    assert [finding["category"] for finding in original_findings] == ["negative_feedback"]
    assert original_findings[0]["confidence"] is None
    assert original_findings[0]["policy_weight"] == 0.9

    project = c.get("/api/project").raise_for_status().json()
    c.put("/api/project", json={
        "name": project["name"], "redact_pii": True,
        "retention_days": project["retention_days"], "disabled": ["negative_feedback"],
    }).raise_for_status()

    incoming = original | {"id": "new-feedback"}
    c.post("/api/traces", json={"traces": [incoming, original]}).raise_for_status()
    assert c.get("/api/traces/new-feedback").json()["findings"] == []
    assert c.get("/api/traces/old-feedback").json()["findings"] == original_findings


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
