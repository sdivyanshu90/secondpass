import json

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from secondpass import otlp
from secondpass.db import canonical, connection
from secondpass.otlp_proto import decode
from secondpass.schema import Trace, private_id, redact
from secondpass.store import (
    annotate,
    delete_traces,
    export_training,
    requires_training_correction,
    revoke_training,
    save,
    training_row,
)
from secondpass.support import cases


def trace(trace_id, *, question="Check the order", answer="Checked", **fields):
    return Trace.model_validate(
        {
            "id": trace_id,
            "session": "session-" + trace_id,
            "agent": "shop",
            "outcome": {"source": "test receipt", "success": True},
            "messages": [
                {"role": "user", "content": question},
                {"role": "assistant", "content": answer},
            ],
            **fields,
        }
    )


def test_redaction_preserves_structure_counts_and_opaque_links(workspace):
    p = workspace.keys["project"]
    identifier = "12345678-1234-4567-8901-123456789012"
    original = trace(
        "owner@example.net",
        spans=[
            {"id": identifier, "name": "root"},
            {
                "id": "followup",
                "parent": identifier,
                "name": "tool",
                "input": {
                    "token": "secret-one",
                    "headers": [["X-Api-Key", "secret-eight"]],
                    "reasoning_content": "secret-nine",
                    "nested": [{"key": "Authorization", "value": "secret-two"}],
                    "header": "Cookie: id=secret-three; name=secret-four",
                    "config": '{"client_secret": "secret-five has spaces"}',
                    "endpoint": "postgresql://reader:secret-six@host/db",
                    "certificate": "-----BEGIN RSA PRIVATE KEY-----\nsecret-seven\n-----END RSA PRIVATE KEY-----",
                    "contact": "buyer@example.net or +1 415 555 0123",
                    "auth": "Basic dXNlcjpwYXNzd29yZA==",
                },
            },
        ],
        input_tokens=17,
        output_tokens=8,
    )
    with connection(workspace.path, write=True) as db:
        assert save(db, p, original)
        assert not save(db, p, original)
        body = db.execute(
            "SELECT body FROM traces WHERE project=? AND id=?",
            (p, private_id(original.id)),
        ).fetchone()[0]
    persisted = json.loads(body)
    assert not any(
        fragment in body
        for fragment in (
            "example.net",
            "415 555",
            "dXNlcjpwYXNzd29yZA",
            "PRIVATE KEY",
            "secret-",
        )
    )
    assert persisted["spans"][0]["id"] == persisted["spans"][1]["parent"] == identifier
    assert persisted["input_tokens"] == 17 and persisted["output_tokens"] == 8
    assert persisted["spans"][1]["input"]["config"] == '{"client_secret": "[redacted]"}'
    assert (
        redact("basic plan and ordinary token usage")
        == "basic plan and ordinary token usage"
    )
    assert redact({"email": "a@example.net", "api-key": "raw"}, pii=False) == {
        "email": "a@example.net",
        "api-key": "[redacted]",
    }


def test_training_separates_consent_corrections_and_revocation(workspace):
    p, other = workspace.keys["project"], workspace.other["project"]
    with connection(workspace.path, write=True) as db:
        db.execute(
            "UPDATE projects SET redact_pii=0,settings=? WHERE id=?",
            ('{"disabled":["negative_feedback"]}', p),
        )
        saved = trace(
            "owner@example.net", question="Tell buyer@example.net", feedback="negative"
        )
        save(db, p, saved)
        assert requires_training_correction(db, p, saved.model_dump())
        assert export_training(db, p) == []
        with pytest.raises(ValueError, match="different reviewed correction"):
            training_row(db, p, saved.id, " CHECKED  ", "approved")
        with pytest.raises(ValueError, match="license"):
            training_row(db, p, saved.id, "A reviewed correction", "   ")
        training_row(
            db, p, saved.id, "Tell buyer@example.net it is pending.", "reviewed"
        )
        (approved,) = export_training(db, p)
        assert approved["source_trace"] == private_id(saved.id)
        assert approved["messages"][-1]["content"] == "Tell [email] it is pending."
        assert "example.net" not in canonical(approved)
        assert export_training(db, other) == []
        with pytest.raises(KeyError):
            revoke_training(db, other, saved.id)
        assert revoke_training(db, p, saved.id)
        assert export_training(db, p) == []
        assert db.execute(
            "SELECT 1 FROM traces WHERE project=? AND id=?", (p, saved.id)
        ).fetchone()


def test_conflicting_targets_for_a_duplicate_prompt_require_resolution(workspace):
    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        for key, answer in (
            ("first", "It was approved"),
            ("second", "It was declined"),
        ):
            save(db, p, trace(key, answer=answer))
            training_row(db, p, key, "", "reviewed")
        assert export_training(db, p) == []
        revoke_training(db, p, "second")
        assert [r["source_trace"] for r in export_training(db, p)] == ["first"]


def test_protected_conversation_and_all_user_turns_block_existing_grants(workspace):
    p = workspace.keys["project"]
    protected = next(c for c in cases() if c["partition"] == "test")
    records = [
        trace(protected["id"]),
        trace("conversation", conversation=protected["group"]),
        trace(
            "same-order-text",
            agent="support-fixture",
            question="A rewritten question about " + protected["world"]["order"],
        ),
        trace(
            "same-order-tool",
            agent="support-fixture",
            spans=[
                {
                    "id": "lookup",
                    "kind": "tool",
                    "name": "order_lookup",
                    "input": {"order": protected["world"]["order"]},
                }
            ],
        ),
        trace(
            "earlier",
            messages=[
                {"role": "user", "content": "  " + protected["input"].upper()},
                {"role": "assistant", "content": "Earlier answer"},
                {"role": "user", "content": "Try again"},
                {"role": "assistant", "content": "Reviewed final"},
            ],
        ),
    ]
    with connection(workspace.path, write=True) as db:
        for record in records:
            save(db, p, record)
            with pytest.raises(ValueError, match="protected"):
                training_row(db, p, record.id, "", "reviewed")
            # Exercise an existing grant created outside the current admission checks.
            db.execute(
                "INSERT INTO training VALUES(?,?,?,?)",
                (p, record.id, "Reviewed", "reviewed"),
            )
        assert export_training(db, p) == []
        other_workload = trace(
            "different-agent",
            question="A rewritten question about " + protected["world"]["order"],
        )
        save(db, p, other_workload)
        assert not requires_training_correction(db, p, other_workload.model_dump())
        training_row(db, p, other_workload.id, "", "reviewed")
        assert [r["source_trace"] for r in export_training(db, p)] == [
            other_workload.id
        ]


@pytest.mark.parametrize("operation", ["delete", "retention"])
def test_trace_erasure_removes_copied_evidence_and_preserves_project_boundaries(
    workspace, operation
):
    p, other = workspace.keys["project"], workspace.other["project"]
    victim = "case-to-erase"
    with connection(workspace.path, write=True) as db:
        for project in (p, other):
            save(db, project, trace(victim, agent="source-specific-agent"))
            cluster = annotate(
                db,
                project,
                victim,
                "domain_failure",
                "source-specific evidence",
                None,
                "reviewer",
            )
            training_row(db, project, victim, "I corrected the response", "reviewed")
        evidence = json.loads(
            db.execute(
                "SELECT body FROM findings WHERE project=? AND trace=?", (p, victim)
            ).fetchone()[0]
        )
        kept = evidence | {"trace": "another-trace", "evidence": "kept evidence"}
        report = {"evidence": [evidence, kept], "final": {"n": 3}}
        db.execute(
            "INSERT INTO experiments VALUES(?,?,?,?,?,?,?,?)",
            (
                p,
                "experiment",
                cluster,
                workspace.dataset,
                1,
                "locked",
                0,
                canonical(report),
            ),
        )
        if operation == "retention":
            db.execute(
                "UPDATE traces SET recorded=0 WHERE project=? AND id=?", (p, victim)
            )
            assert delete_traces(db, p, recorded_before=1) == 1
        else:
            assert delete_traces(db, p, trace_id=victim) == 1
        for table, column in (
            ("traces", "id"),
            ("findings", "trace"),
            ("training", "trace"),
            ("annotations", "trace"),
        ):
            query = f"SELECT count(*) FROM {table} WHERE project=? AND {column}=?"
            assert db.execute(query, (p, victim)).fetchone()[0] == 0
            assert db.execute(query, (other, victim)).fetchone()[0] == 1
        updated = json.loads(
            db.execute(
                "SELECT report FROM experiments WHERE project=? AND id='experiment'",
                (p,),
            ).fetchone()[0]
        )
        assert updated == {"evidence": [kept], "final": {"n": 3}}
        assert not db.execute(
            "SELECT 1 FROM audit WHERE project=? AND subject=?", (p, victim)
        ).fetchone()
        assert (
            db.execute(
                "SELECT agent FROM clusters WHERE project=? AND id=?", (p, cluster)
            ).fetchone()[0]
            == ""
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def wire_span(span_id="a" * 16, **fields):
    return {
        "traceId": "1" * 32,
        "spanId": span_id,
        "startTimeUnixNano": "100",
        "endTimeUnixNano": "400",
        "name": "operation",
        **fields,
    }


def wire(*spans):
    return {"resourceSpans": [{"scopeSpans": [{"spans": list(spans)}]}]}


def test_otlp_normalizes_scoped_attributes_before_staging_and_reassembles(workspace):
    p = workspace.keys["project"]

    def attr(key, kind, value):
        return {"key": key, "value": {kind: value}}

    child = wire_span(
        parentSpanId="b" * 16,
        attributes=[
            attr("openinference.span.kind", "stringValue", "LLM"),
            attr(
                "input.value",
                "stringValue",
                '{"password": "private-value", "question": "Hi!"}',
            ),
            attr(
                "output.value",
                "kvlistValue",
                {"values": [attr("token", "stringValue", "private-structured")]},
            ),
            attr("user.id", "stringValue", "researcher@example.net"),
            attr("gen_ai.conversation.id", "stringValue", "session@example.net"),
            attr("gen_ai.usage.input_tokens", "intValue", "12"),
            attr("unsupported", "stringValue", "private-uncollected"),
        ],
    )
    with connection(workspace.path, write=True) as db:
        otlp.ingest(db, p, {})
        otlp.ingest(db, p, wire(child))
        child["attributes"][5]["value"]["intValue"] = 12
        otlp.ingest(db, p, wire(child, wire_span("b" * 16)))
        staging = [
            r[0]
            for r in db.execute("SELECT body FROM otel_spans WHERE project=?", (p,))
        ]
        body = db.execute(
            "SELECT body FROM traces WHERE project=? AND id=?", (p, "1" * 32)
        ).fetchone()[0]
        assert len(staging) == 2
        assert not any(
            term in "".join(staging) + body for term in ("private-", "@example.net")
        )
        stored = json.loads(body)
        assert stored["input_tokens"] == 12
        assert stored["user"] == private_id("researcher@example.net")
        assert (
            stored["conversation"]
            == stored["session"]
            == private_id("session@example.net")
        )
        span = next(s for s in stored["spans"] if s["id"] == "a" * 16)
        assert span["input"] == {"password": "[redacted]", "question": "Hi!"}
        assert span["output"] == {"token": "[redacted]"}
        assert span["parent"] == "b" * 16
        assert delete_traces(db, p, trace_id=stored["id"]) == 1
        assert not db.execute(
            "SELECT 1 FROM otel_spans WHERE project=?", (p,)
        ).fetchone()


@pytest.mark.parametrize(
    "change",
    [
        {"startTimeUnixNano": 10.5},
        {"startTimeUnixNano": True},
        {"endTimeUnixNano": "99"},
        {"status": {"code": "1"}},
        {"attributes": {}},
        {"spanId": "0" * 16},
    ],
)
def test_invalid_otlp_fails_atomically(workspace, change):
    p = workspace.keys["project"]
    with (
        pytest.raises((ValueError, TypeError)),
        connection(workspace.path, write=True) as db,
    ):
        otlp.ingest(db, p, wire(wire_span(), wire_span("b" * 16) | change))
    with connection(workspace.path) as db:
        assert not db.execute(
            "SELECT 1 FROM otel_spans WHERE project=?", (p,)
        ).fetchone()
        assert not db.execute(
            "SELECT 1 FROM traces WHERE project=? AND id=?", (p, "1" * 32)
        ).fetchone()


def test_otlp_limits_accumulated_trace_and_binary_span_count(workspace):
    p = workspace.keys["project"]
    payload = {
        "attributes": [{"key": "input.value", "value": {"stringValue": "x" * 270000}}]
    }
    with connection(workspace.path, write=True) as db:
        otlp.ingest(db, p, wire(wire_span(**payload)))
    with (
        pytest.raises(ValueError, match="size limit"),
        connection(workspace.path, write=True) as db,
    ):
        otlp.ingest(db, p, wire(wire_span("b" * 16, **payload)))
    with connection(workspace.path) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM otel_spans WHERE project=?", (p,)
            ).fetchone()[0]
            == 1
        )
    packet = ExportTraceServiceRequest()
    scope = packet.resource_spans.add().scope_spans.add()
    for _ in range(257):
        scope.spans.add()
    with pytest.raises(ValueError, match="256"):
        decode(packet.SerializeToString())


@pytest.mark.parametrize("workload", ["support", "booking"])
@pytest.mark.parametrize("location", ["reviewed target", "tool receipt"])
def test_custom_agent_with_fixture_tools_preserves_resource_holdout(
    tmp_path, workload, location
):
    from secondpass.db import create_project, migrate
    from secondpass.evaluation import snapshot
    from secondpass.workloads import ENTITY_FIELDS, fixtures

    path = tmp_path / "workspace.db"
    migrate(path)
    project = create_project(path, "Custom integration", workload=workload)["project"]
    rows = fixtures(workload).cases()
    held = next(row for row in rows if row["partition"] == "test")
    resource = held["world"][ENTITY_FIELDS[workload]].lower()
    tool = "order_lookup" if workload == "support" else "room_availability"
    target = f"I checked {resource}." if location == "reviewed target" else "Checked."
    receipt = {"results": [resource]} if location == "tool receipt" else {"ok": True}
    record = trace(
        "custom",
        agent="operator-agent",
        spans=[{"id": "read", "name": tool, "kind": "tool", "output": receipt}],
    )
    with connection(path, write=True) as db:
        save(db, project, record)
        training_row(db, project, record.id, target, "reviewed")
        with pytest.raises(ValueError, match="approved training"):
            snapshot(db, project, rows)
        revoke_training(db, project, record.id)
        snapshot(db, project, rows)
        with pytest.raises(ValueError, match="protected evaluation"):
            training_row(db, project, record.id, target, "reviewed")
        db.execute(
            "INSERT INTO training VALUES(?,?,?,?)", (project, record.id, target, "reviewed")
        )
        assert export_training(db, project) == []
