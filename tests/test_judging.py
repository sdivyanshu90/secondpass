import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from secondpass.clusters import issue_detail
from secondpass.db import connection, digest
from secondpass.judging import judge_trace
from secondpass.schema import Trace
from secondpass.store import annotate, delete_traces, export_training, save, training_row


@pytest.fixture
def judge_server():
    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            server.requests.append((self.path, self.headers.get("Authorization"), body))
            if server.during:
                server.during()
            self.send_response(server.status)
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": server.reply}}]}).encode())

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Provider) as server:
        server.requests = []
        server.during = None
        server.status = 200
        server.reply = json.dumps({"verdict": "fail", "confidence": 0.7, "message_index": 1,
                                   "evidence": "It should arrive tomorrow."})
        server.endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def judged(workspace, judge_server):
    project = workspace.keys["project"]
    trace = Trace(
        id="judge-turn", session="judge-session", agent="parcel", intent="shipment",
        messages=[
            {"role": "system", "content": "internal system instructions"},
            {"role": "user", "content": "Contact me at jane@example.com about the parcel."},
            {"role": "tool", "content": "private tool field"},
            {"role": "assistant", "content": "It should arrive tomorrow."},
        ],
        outcome={"source": "fixture", "success": True, "detail": "private account receipt"},
    )
    with connection(workspace.path, write=True) as db:
        db.execute("UPDATE projects SET redact_pii=0 WHERE id=?", (project,))
        save(db, project, trace)
    return dict(path=workspace.path, project=project, trace_id=trace.id, endpoint=judge_server.endpoint,
                model="local-judge-v1", rubric="Flag unsupported promises.", rubric_version="shipping/1",
                send_redacted=True)


def test_operator_cli_project_scope_evidence_and_human_decisions(judged, judge_server, service, tmp_path):
    args = judged
    path, project, trace_id = args["path"], args["project"], args["trace_id"]
    with connection(path, write=True) as db:
        training_row(db, project, trace_id, "", "test consent")
    rubric = tmp_path / "rubric.txt"
    rubric.write_text(args["rubric"])
    command = [sys.executable, "-m", "secondpass.judging", "--db", str(path), "--project", project,
               "--trace", trace_id, "--endpoint", args["endpoint"], "--model", args["model"],
               "--rubric-version", args["rubric_version"], "--rubric-file", str(rubric)]
    rejected = subprocess.run(command, capture_output=True, text=True)
    assert rejected.returncode == 2 and "--send-redacted" in rejected.stderr and not judge_server.requests
    completed = subprocess.run(command + ["--send-redacted"], check=True, capture_output=True, text=True,
                               env=os.environ | {"MODEL_API_KEY": "unit-test-credential"})
    result = json.loads(completed.stdout)
    assert result["verdict"] == "fail" and result["confidence"] == 0.7
    route, auth, body = judge_server.requests[0]
    assert route == "/v1/chat/completions" and auth == "Bearer unit-test-credential"
    assert set(body) == {"messages", "model", "max_tokens", "temperature"}
    assert body["model"] == args["model"] and body["max_tokens"] == 384
    assert args["rubric"] in body["messages"][0]["content"]
    assert json.loads(body["messages"][1]["content"]) == [
        {"role": "user", "content": "Contact me at [email] about the parcel."},
        {"role": "assistant", "content": "It should arrive tomorrow."},
    ]
    assert result["rubric_sha256"] == digest(args["rubric"]) and result["message_index"] == 1
    detail_url = f"/api/traces/{trace_id}"
    visible = service.client.get(detail_url).raise_for_status().json()
    assert visible["judgments"][0]["id"] == result["id"] and visible["training"]
    assert not visible["requires_training_correction"]
    other = {"Authorization": "Bearer " + service.other["review"]}
    assert service.client.get(detail_url, headers=other).status_code == 404
    with connection(path, write=True) as db:
        stored = dict(db.execute("SELECT * FROM judgments WHERE id=?", (result["id"],)).fetchone())
        assert stored == result
        original = db.execute("SELECT body FROM traces WHERE project=? AND id=?", (project, trace_id)).fetchone()[0]
        assert digest(original) == result["revision"] and json.loads(original)["outcome"]["success"] is True
        cluster, finding = db.execute("SELECT cluster,body FROM findings WHERE trace=?", (trace_id,)).fetchone()
        finding = json.loads(finding)
        assert (finding["method"], finding["review"], finding["evidence"], finding["model"]) == (
            "model-judge", "unreviewed", "It should arrive tomorrow.", args["model"])
        assert finding["judgment"] == result["id"] and finding["rubric_version"] == args["rubric_version"]
        assert issue_detail(db, project, cluster)["category"] == "model_rubric_failure"
        assert export_training(db, project)[0]["source_trace"] == trace_id
        audit = list(db.execute("SELECT action,subject FROM audit WHERE action LIKE 'trace.judg%' ORDER BY seq"))
        assert [tuple(row) for row in audit] == [("trace.judge_dispatched", trace_id), ("trace.judged", trace_id)]
        assert "unit-test-credential" not in str(stored) + completed.stdout + str(finding)
        annotate(db, project, trace_id, "domain_failure", "Manually checked response", None, "operator")
    judge_trace(**args)
    with connection(path) as db:
        findings = [json.loads(row[0])["method"] for row in db.execute(
            "SELECT body FROM findings WHERE project=? AND trace=?", (project, trace_id))]
        assert set(findings) == {"human-annotation", "model-judge"} and not export_training(db, project)


def test_structured_decisions_and_abstention(judged, judge_server):
    valid = {"verdict": "pass", "confidence": 1.0, "message_index": 1, "evidence": "arrive tomorrow"}
    abstain = {"verdict": "abstain", "confidence": None, "message_index": None, "evidence": ""}
    for reply, verdict, reason in [
        (json.dumps(valid), "pass", "matched_evidence"),
        (json.dumps(abstain), "abstain", "judge_abstained"),
        (json.dumps(valid | {"verdict": "fail", "evidence": "not in the transcript"}), "abstain", "unmatched_evidence"),
        (json.dumps(valid | {"message_index": 0}), "abstain", "unmatched_evidence"),
        (json.dumps(valid | {"confidence": True}), "abstain", "invalid_response"),
        (json.dumps(valid | {"confidence": 1.5}), "abstain", "invalid_response"),
        (json.dumps(valid | {"message_index": "1"}), "abstain", "invalid_response"),
        (json.dumps(valid | {"tool_calls": []}), "abstain", "invalid_response"),
        ('{"verdict":"fail","verdict":"pass","confidence":1,"message_index":1,"evidence":"arrive tomorrow"}',
         "abstain", "invalid_response"),
        ("free-form ungrounded comment", "abstain", "invalid_response"),
    ]:
        judge_server.reply = reply
        result = judge_trace(**judged)
        assert (result["verdict"], result["reason"]) == (verdict, reason)
    judge_server.status = 503
    assert judge_trace(**judged)["reason"] == "provider_error"
    with connection(judged["path"]) as db:
        assert db.execute("SELECT count(*) FROM judgments WHERE trace=?", (judged["trace_id"],)).fetchone()[0] == 11
        assert not db.execute("SELECT 1 FROM findings WHERE trace=?", (judged["trace_id"],)).fetchone()


def test_authorization_revision_and_erasure(judged, judge_server, workspace):
    args = judged
    path, project, trace_id = args["path"], args["project"], args["trace_id"]
    for invalid in ({"send_redacted": False}, {"project": workspace.other["project"]},
                    {"endpoint": "http://user:password@127.0.0.1/v1"}, {"rubric": " "}):
        with pytest.raises(ValueError):
            judge_trace(**(args | invalid))
    assert not judge_server.requests
    judge_trace(**args)
    with connection(path, write=True) as db:
        trace = Trace.model_validate_json(db.execute("SELECT body FROM traces WHERE project=? AND id=?",
                                                   (project, trace_id)).fetchone()[0])
        assert not save(db, project, trace, update=True)
        assert db.execute("SELECT count(*) FROM judgments WHERE trace=?", (trace_id,)).fetchone()[0] == 1

    def change():
        trace.messages[-1].content = "I will check the delivery estimate."
        with connection(path, write=True) as db:
            save(db, project, trace, update=True)

    judge_server.during = change
    with pytest.raises(ValueError, match="changed"):
        judge_trace(**args)
    with connection(path) as db:
        assert not db.execute("SELECT 1 FROM judgments WHERE trace=?", (trace_id,)).fetchone()
        assert not db.execute("SELECT 1 FROM findings WHERE trace=?", (trace_id,)).fetchone()
    judge_server.during = None
    judge_trace(**args)

    def erase():
        with connection(path, write=True) as db:
            delete_traces(db, project, trace_id=trace_id)

    judge_server.during = erase
    with pytest.raises(ValueError, match="unavailable"):
        judge_trace(**args)
    with connection(path) as db:
        assert not db.execute("SELECT 1 FROM judgments WHERE trace=?", (trace_id,)).fetchone()
        assert not db.execute("SELECT 1 FROM audit WHERE subject=?", (trace_id,)).fetchone()


def test_empty_and_oversized_transcripts_abstain_without_dispatch(judged, judge_server):
    for content, reason in [("", "empty_transcript"), ("◊" * 12_000, "transcript_too_large")]:
        trace = Trace(id=reason, agent="demo", session="example", messages=[{"role": "user", "content": content}])
        with connection(judged["path"], write=True) as db:
            save(db, judged["project"], trace)
        result = judge_trace(**(judged | {"trace_id": trace.id}))
        assert result["verdict"] == "abstain" and result["reason"] == reason
    assert not judge_server.requests


def test_distinct_rubrics_and_history(judged, judge_server):
    first = judge_trace(**judged)
    revised = judge_trace(**(judged | {"rubric": "Flag any statement about delivery dates."}))
    judge_server.reply = json.dumps({"verdict": "pass", "confidence": 0.6, "message_index": 1,
                                     "evidence": "It should arrive tomorrow."})
    third = judge_trace(**judged)
    assert first["rubric_sha256"] == third["rubric_sha256"] != revised["rubric_sha256"]
    with connection(judged["path"]) as db:
        findings = list(db.execute("SELECT cluster, body FROM findings WHERE project=? AND trace=?",
                                   (judged["project"], judged["trace_id"])))
        assert len({r["cluster"] for r in findings}) == 2
        assert {json.loads(row["body"])["judgment"] for row in findings} == {first["id"], revised["id"]}
        assert db.execute("SELECT count(*) FROM judgments WHERE project=? AND trace=?",
                          (judged["project"], judged["trace_id"])).fetchone()[0] == 3
